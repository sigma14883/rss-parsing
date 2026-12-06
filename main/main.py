"""
Автопостинг новостей Омска: RSS АБН24 -> страница статьи -> рерайт GigaChat -> пост во ВКонтакте.

Работает как планировщик: раз в POLL_INTERVAL_MINUTES читает общую RSS-ленту,
отбирает новости Омска (по URL), публикует только новые (по guid).
"""
import asyncio
import email.utils
import json
import logging
import os
import tempfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from gigachat import GigaChat
from gigachat.models import Chat, Messages, MessagesRole
from vk_api import VkApi
from vk_api.upload import VkUpload
from vk_api.utils import get_random_id

load_dotenv()
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')

# --- Источник ---
RSS_URL = os.getenv('RSS_URL', 'https://abnews.ru/rss/type/feed')
OMSK_URL_MARKER = os.getenv('OMSK_URL_MARKER', '/siberia/news/omsk/')

# --- Планировщик ---
POLL_INTERVAL = int(os.getenv('POLL_INTERVAL_MINUTES', '10')) * 60
MAX_ITEM_AGE = timedelta(hours=int(os.getenv('MAX_ITEM_AGE_HOURS', '3')))
MAX_POSTS_PER_CYCLE = int(os.getenv('MAX_POSTS_PER_CYCLE', '5'))
STATE_FILE = os.getenv('STATE_FILE', '/app/data/seen.json')
MAX_SEEN = 2000
HTTP_HEADERS = {'User-Agent': 'Mozilla/5.0 (compatible; autopost-bot/1.0)'}

# --- VK ---
VK_API_TOKEN = os.getenv('VK_API_TOKEN')
VK_GROUP_ID = abs(int(os.getenv('VK_GROUP_ID', '0')))
# Токен пользователя — администратора группы (права wall, photos). Необязателен.
# Токен сообщества не умеет загружать фото на стену (ВК: [27] method is unavailable with group auth).
VK_USER_TOKEN = os.getenv('VK_USER_TOKEN')
# Если фото загрузить нельзя: 'link' — прикрепить ссылку на статью (ВК сам покажет карточку
# с картинкой), 'none' — публиковать только текст.
IMAGE_FALLBACK = os.getenv('IMAGE_FALLBACK', 'link').lower()
photo_upload_disabled = False

# --- GigaChat рерайтер (опционально) ---
GIGACHAT_CREDENTIALS = os.getenv('GIGACHAT_CREDENTIALS')
GIGACHAT_SCOPE = os.getenv('GIGACHAT_SCOPE', 'GIGACHAT_API_PERS')
GIGACHAT_MODEL = os.getenv('GIGACHAT_MODEL', 'GigaChat')
REWRITE_ENABLED = bool(GIGACHAT_CREDENTIALS)

REWRITE_SYSTEM_PROMPT = (
    "Ты — редактор новостей для городского паблика Омска. Перефразируй присланную новость своими "
    "словами в живом, нейтральном тоне, но строго сохраняй все факты, числа, даты, время, места и "
    "имена. Их менять, терять или искажать нельзя. "
    "Убери ссылки, упоминания источников (например 'по данным АБН24', 'сообщило') и упоминания вида @username. "
    "Можно изредка уместно добавить эмодзи (не больше 1-2 на пост). "
    "В конце, если по смыслу уместно (погода, мероприятие, дедлайн, акция), можно добавить короткое "
    "обращение к читателям. Если повода нет, не придумывай. "
    "Не добавляй новых фактов и не используй кавычки вокруг всего текста. "
    "Верни только готовый текст поста, без пояснений и преамбул."
)

giga_client = None
if REWRITE_ENABLED:
    giga_client = GigaChat(
        credentials=GIGACHAT_CREDENTIALS,
        scope=GIGACHAT_SCOPE,
        model=GIGACHAT_MODEL,
        verify_ssl_certs=False,  # НУЦ Минцифры; для строгой проверки поставь True и добавь сертификат
    )

# Если задан VK_USER_TOKEN, и загрузка фото, и публикация идут через него (from_group=1 — пост от имени группы).
vk_session = VkApi(token=VK_USER_TOKEN or VK_API_TOKEN)
vk = vk_session.get_api()
uploader = VkUpload(vk)


# ---------------------------------------------------------------- состояние

def load_seen() -> set:
    if not os.path.exists(STATE_FILE):
        return set()
    try:
        with open(STATE_FILE, 'r', encoding='utf-8') as f:
            return set(json.load(f))
    except (OSError, json.JSONDecodeError) as e:
        logging.error(f'Cannot read state file, starting fresh: {e}')
        return set()


def save_seen(seen: set) -> None:
    os.makedirs(os.path.dirname(STATE_FILE) or '.', exist_ok=True)
    # Храним только последние MAX_SEEN guid, чтобы файл не рос бесконечно.
    trimmed = list(seen)[-MAX_SEEN:]
    tmp = STATE_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(trimmed, f, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)


# ---------------------------------------------------------------- RSS

def fetch_feed() -> list:
    """Возвращает список новостей из RSS: guid, link, title, description, pub."""
    resp = requests.get(RSS_URL, headers=HTTP_HEADERS, timeout=20)
    resp.raise_for_status()
    root = ET.fromstring(resp.content)
    items = []
    for node in root.iter('item'):
        link = (node.findtext('link') or '').strip()
        guid = (node.findtext('guid') or link).strip()
        pub_raw = node.findtext('pubDate')
        try:
            pub = email.utils.parsedate_to_datetime(pub_raw) if pub_raw else None
        except (TypeError, ValueError):
            pub = None
        items.append({
            'guid': guid,
            'link': link,
            'title': (node.findtext('title') or '').strip(),
            'description': (node.findtext('description') or '').strip(),
            'pub': pub,
        })
    return items


# ---------------------------------------------------------------- страница статьи

def fetch_article(url: str):
    """Возвращает (image_url, title, body_text) со страницы статьи."""
    resp = requests.get(url, headers=HTTP_HEADERS, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, 'html.parser')

    og_image = soup.find('meta', attrs={'property': 'og:image'})
    image_url = og_image['content'] if og_image and og_image.get('content') else None

    h1 = soup.find('h1')
    title = h1.get_text(strip=True) if h1 else ''

    paragraphs = []
    if h1:
        for tag in h1.find_all_next(['p', 'h2']):
            if tag.name == 'h2':  # начались блоки «Новости партнеров», «Все новости»
                break
            text = tag.get_text(' ', strip=True)
            if text.startswith('Автор'):
                break
            # короткие строки — подписи к фото, «Партнерский анонс» и т.п.
            if len(text) < 30 or text.startswith('Ранее АБН24'):
                continue
            paragraphs.append(text)

    return image_url, title, '\n\n'.join(paragraphs)


def download_image(url: str):
    """Скачивает картинку во временный файл, возвращает путь или None."""
    try:
        resp = requests.get(url, headers=HTTP_HEADERS, timeout=20)
        resp.raise_for_status()
        fd, path = tempfile.mkstemp(suffix='.jpg')
        with os.fdopen(fd, 'wb') as f:
            f.write(resp.content)
        return path
    except requests.RequestException as e:
        logging.error(f'Cannot download image {url}: {e}')
        return None


# ---------------------------------------------------------------- GigaChat

def rewrite_text(text: str) -> str:
    """Перефразирует текст через GigaChat. При ошибке возвращает исходный текст."""
    if not REWRITE_ENABLED or not text or not text.strip():
        return text
    try:
        response = giga_client.chat(
            Chat(
                messages=[
                    Messages(role=MessagesRole.SYSTEM, content=REWRITE_SYSTEM_PROMPT),
                    Messages(role=MessagesRole.USER, content=text),
                ],
                temperature=0.7,
            )
        )
        rewritten = response.choices[0].message.content.strip()
        return rewritten if rewritten else text
    except Exception as e:
        logging.error(f'GigaChat rewrite failed: {e}')
        return text


# ---------------------------------------------------------------- VK

def publish_to_vk(item: dict, article_title: str, body: str, image_path):
    global photo_upload_disabled
    source_text = f"{article_title or item['title']}\n\n{body or item['description']}".strip()
    text = rewrite_text(source_text)
    post_text = text

    attachments = []
    if image_path and not photo_upload_disabled:
        try:
            photos = uploader.photo_wall(photos=[image_path], group_id=VK_GROUP_ID)
            attachments += [f"photo{p['owner_id']}_{p['id']}" for p in photos
                            if 'owner_id' in p and 'id' in p]
        except Exception as e:
            if '[27]' in str(e) or 'group auth' in str(e):
                # Токен сообщества не может грузить фото: больше не пытаемся, пока не зададут VK_USER_TOKEN.
                photo_upload_disabled = True
                logging.warning('Group token cannot upload photos; set VK_USER_TOKEN to enable. '
                                f'Fallback mode: {IMAGE_FALLBACK}')
            else:
                logging.error(f'VK photo upload failed: {e}')

    if not attachments and IMAGE_FALLBACK == 'link':
        # Ссылка на статью: ВК строит карточку-превью с картинкой сам.
        attachments.append(item['link'])

    response = vk.wall.post(
        owner_id=-VK_GROUP_ID,
        message=post_text,
        attachments=','.join(attachments),
        from_group=1,
        random_id=get_random_id(),
    )
    logging.info(f"Posted to VK: post_id={response.get('post_id')} | {item['title']}")


def process_item(item: dict) -> None:
    image_url, article_title, body = fetch_article(item['link'])
    image_path = download_image(image_url) if image_url and not photo_upload_disabled else None
    try:
        publish_to_vk(item, article_title, body, image_path)
    finally:
        if image_path and os.path.exists(image_path):
            os.remove(image_path)


# ---------------------------------------------------------------- планировщик

async def main():
    if not (VK_USER_TOKEN or VK_API_TOKEN) or not VK_GROUP_ID:
        raise SystemExit('Задайте VK_API_TOKEN (или VK_USER_TOKEN) и VK_GROUP_ID')

    first_run = not os.path.exists(STATE_FILE)
    seen = load_seen()

    while True:
        try:
            items = await asyncio.to_thread(fetch_feed)
            omsk = [i for i in items if OMSK_URL_MARKER in i['link']]
            new = [i for i in omsk if i['guid'] not in seen]

            if first_run:
                # Первый запуск: всё, что уже есть в ленте, помечаем как виденное и не постим.
                seen.update(i['guid'] for i in omsk)
                save_seen(seen)
                first_run = False
                logging.info(f'First run: marked {len(omsk)} existing Omsk items as seen')
            else:
                now = datetime.now(timezone.utc)
                # От старых к новым; лишнее сверх лимита уйдёт в следующий цикл.
                new.sort(key=lambda i: i['pub'] or now)
                posted = 0
                for item in new:
                    if posted >= MAX_POSTS_PER_CYCLE:
                        break
                    if item['pub'] and now - item['pub'] > MAX_ITEM_AGE:
                        seen.add(item['guid'])  # слишком старая — пропускаем без поста
                        continue
                    try:
                        await asyncio.to_thread(process_item, item)
                        posted += 1
                    except Exception as e:
                        logging.error(f"Failed to publish {item['link']}: {e}")
                    seen.add(item['guid'])
                    save_seen(seen)
                if new:
                    logging.info(f'Cycle done: {len(new)} new, {posted} posted')
        except Exception as e:
            logging.error(f'Cycle error: {e}')

        await asyncio.sleep(POLL_INTERVAL)


if __name__ == '__main__':
    logging.info('Starting Omsk RSS autopost')
    asyncio.run(main())
