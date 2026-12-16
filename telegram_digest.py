"""
텔레그램 메시지 / PDF 수집 (수집 구간은 common.get_window: 어제 00:00 ~ 오늘 00:00 KST)
"""
import os
import asyncio
import hashlib

from telethon import TelegramClient
from telethon.sessions import StringSession

from common import KST, get_window
from drive_upload import sanitize_filename
import domestic_filter

# 수집하지 않는 채널 (이름에 포함되면 제외, '|' 구분)
EXCLUDE_CHANNELS = [s.strip().casefold() for s in
                    os.environ.get("EXCLUDE_CHANNELS", "BULL NEWS|트리니티 주식 정보").split("|") if s.strip()]


async def run_telegram_digest(download_dir: str = "downloads", messages=None, pdf_paths=None, pdf_links=None):
    """반환: (messages: list[dict], pdf_paths: list[str])
    messages/pdf_paths 리스트를 밖에서 넘기면 거기에 계속 쌓는다 -> 전체 시간 초과로 취소돼도 그때까지 모은 것을 쓸 수 있다."""
    start, end = get_window()
    api_id = int(os.environ['TELEGRAM_API_ID'])
    api_hash = os.environ['TELEGRAM_API_HASH']
    session = os.environ['TELEGRAM_SESSION_STRING']

    messages = [] if messages is None else messages
    pdf_paths = [] if pdf_paths is None else pdf_paths
    pdf_links = {} if pdf_links is None else pdf_links   # PDF 파일명 -> (텔레그램 링크, 보낸 시각)
    seen_hashes = set()
    os.makedirs(download_dir, exist_ok=True)

    client = TelegramClient(StringSession(session), api_id, api_hash)
    await client.connect()
    try:
        async for dialog in client.iter_dialogs():
            if not (dialog.is_channel or dialog.is_group):
                continue
            chat = dialog.name
            if any(x in chat.casefold() for x in EXCLUDE_CHANNELS):
                continue
            clean_chat = sanitize_filename(chat)
            username = getattr(dialog.entity, "username", None)
            # 공개 채널은 t.me/이름/번호, 비공개 채널·슈퍼그룹은 t.me/c/ID/번호 (참여자만 열림), 일반 그룹은 링크 없음
            base_link = (f"https://t.me/{username}" if username
                         else f"https://t.me/c/{dialog.entity.id}" if dialog.is_channel else "")
            async for message in client.iter_messages(dialog.id):
                msg_dt = message.date.astimezone(KST)
                if msg_dt < start:
                    break
                if msg_dt >= end:      # 구간 이후(07:00 이후) 메시지는 다음 날 구간으로 넘긴다
                    continue
                text = message.text or ""
                link = f"{base_link}/{message.id}" if base_link else ""
                if text.strip():
                    messages.append({"시각": msg_dt.strftime('%Y-%m-%d %H:%M'), "채널": chat, "내용": text, "링크": link})

                if message.file and message.file.ext == '.pdf':
                    name = message.file.name or 'document.pdf'
                    if domestic_filter.is_domestic_by_name(name, text):   # 국내 종목 리포트는 다운로드도 하지 않음
                        domestic_filter.SKIPPED.append(name)
                        continue
                    filepath = os.path.join(download_dir, f"[{clean_chat}] {sanitize_filename(name)}")
                    try:
                        await asyncio.wait_for(message.download_media(file=filepath), timeout=int(os.environ.get('PDF_DL_TIMEOUT_SEC', '90')))
                        if domestic_filter.is_domestic_by_text(domestic_filter.first_page_text(filepath)):   # 첫 쪽에 국내 종목코드
                            os.remove(filepath)
                            domestic_filter.SKIPPED.append(name)
                            continue
                        with open(filepath, 'rb') as fh:
                            h = hashlib.sha256(fh.read()).hexdigest()
                        if h in seen_hashes:      # 여러 채널에 재전달된 동일 PDF
                            os.remove(filepath)
                        else:
                            seen_hashes.add(h)
                            pdf_paths.append(filepath)
                            pdf_links[os.path.basename(filepath)] = (link, msg_dt.strftime('%Y-%m-%d %H:%M'))
                        await asyncio.sleep(2)
                    except Exception as e:
                        print(f"⚠️ PDF 다운로드 실패 (건너뜀): {e}")
    finally:
        await client.disconnect()

    messages.reverse()   # 오래된 것 -> 최신 순
    return messages, pdf_paths
