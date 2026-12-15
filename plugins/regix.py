import re
import os
import sys 
import math
import time
import asyncio 
import logging
import json
import tempfile
from .utils import STS
from database import db 
from .test import CLIENT , start_clone_bot
from config import Config, temp
from translation import Translation
from pyrogram import Client, filters 
#from pyropatch.utils import unpack_new_file_id
from pyrogram.errors import FloodWait, MessageNotModified, RPCError
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup, CallbackQuery, Message 

CLIENT = CLIENT()
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
TEXT = Translation.TEXT1

@Client.on_callback_query(filters.regex(r'^start_public'))
async def pub_(bot, message):
    user = message.from_user.id
    temp.CANCEL[user] = False
    parts = message.data.split("_", 2)
    if len(parts) < 3:
        return await message.answer("Invalid forwarding request.", show_alert=True)
    frwd_id = parts[2]
    if temp.lock.get(user) and str(temp.lock.get(user)) == "True":
        return await message.answer("please wait until previous task complete", show_alert=True)
    sts = STS(frwd_id)
    if not sts.verify():
        await sts.load()
    if not sts.verify():
        await message.answer("your are clicking on my old button", show_alert=True)
        return await message.message.delete()
    i = sts.get(full=True)
    if i.TO in temp.IS_FRWD_CHAT or temp.lock.get(user):
        return await message.answer("In Target chat a task is progressing. please wait until task complete", show_alert=True)

    temp.lock[user] = True
    try:
        await message.message.edit("<b>Starting forwarding...</b>", reply_markup=None)
    except Exception:
        pass

    task = asyncio.create_task(run_forwarding(bot, user, frwd_id, message.message, sts, resume=False))
    temp.FORWARD_TASKS[user] = task
    return await message.answer()


async def run_forwarding(bot, user, frwd_id, m, sts, resume=False):
    """Run a forwarding job, optionally restoring it after a bot restart."""
    temp.CANCEL[user] = False
    i = sts.get(full=True)
    _bot, caption, forward_tag, data, protect, button = await sts.get_data(user, sts.get("account_id"))
    disabled_filters = set(data.get('filters') or [])
    keywords = [str(x).lower() for x in (data.get('keywords') or []) if str(x).strip()]
    extensions = [str(x).lower().lstrip('.') for x in (data.get('extensions') or []) if str(x).strip()]
    media_size = data.get('media_size')
    skip_duplicate = bool(data.get('skip_duplicate'))
    seen_media = set()

    if not _bot:
        if not resume:
            return await msg_edit(m, "<b>You didn't added any bot. Please add a bot using /settings !</b>", wait=True)
        await db.rmve_frwd(user)
        return

    try:
        account_id = sts.get("account_id") or _bot.get("id")
        client = await start_clone_bot(CLIENT.client(_bot, name=f"FORWARD_{user}_{account_id}"))
    except Exception as e:
        logger.exception("Unable to start forwarding client")
        temp.lock[user] = False
        temp.FORWARD_TASKS.pop(user, None)
        if not resume:
            return await msg_edit(m, f"<b>Unable to start forwarding client.</b>", wait=True)
        return

    try:
        # On a fresh start this is the normal verification flow. On resume the
        # old progress message is kept intact and only its progress is edited.
        if not resume:
            await send(client, user, Translation.FORWARDING_STARTED)
            await msg_edit(m, "<b>verifying your data's, please wait..</b>")
            try:
                await client.get_messages(sts.get("FROM"), sts.get("limit"))
            except Exception:
                await msg_edit(m, f"**Source chat may be a private channel / group. Use userbot (user must be member over there) or if Make Your [Bot](t.me/{_bot['username']}) an admin over there**", retry_btn(frwd_id), True)
                return await stop(client, user, remove_job=True)
            try:
                k = await client.send_message(i.TO, "Testing")
                await k.delete()
            except Exception:
                await msg_edit(m, f"**Please Make Your [UserBot / Bot](t.me/{_bot['username']}) Admin In Target Channel With Full Permissions**", retry_btn(frwd_id), True)
                return await stop(client, user, remove_job=True)
            temp.forwardings += 1
            temp.IS_FRWD_CHAT.append(i.TO)
            temp.lock[user] = True
            sts.add(time=True)
            # Store the exact existing progress message so restart can reuse it.
            await db.add_frwd(user, frwd_id, {
                'message_id': m.id,
                'message_chat_id': user,
                'state': dict(sts.data[sts.id]),
            })
            await msg_edit(m, "<b>Processing...</b>")
        else:
            # Recreate only the in-memory state needed by the existing status UI.
            temp.forwardings += 1
            if i.TO not in temp.IS_FRWD_CHAT:
                temp.IS_FRWD_CHAT.append(i.TO)
            temp.lock[user] = True
            await msg_edit(m, "<b>Processing...</b>")

        sleep = 1 if _bot['is_bot'] else 10
        MSG = []
        pling = 0
        async def mark_pending_skipped():
            nonlocal MSG
            if MSG:
                sts.add('skip', len(MSG))
                MSG = []
                await sts.persist(user)
        await edit(m, 'Progressing', 10, sts)
        total = int(sts.get('total') or 0)
        fetched = int(sts.get('fetched') or 0)
        remaining = max(0, total - fetched)
        if remaining <= 0:
            await finish_job(client, user, m, sts)
            return

        source_chat = sts.get('FROM')
        start_id = int(sts.get('skip') or 0) + 1
        end_id = int(sts.get('limit') or 0)
        batch_size = 100

        # Read the exact message-id range directly. This avoids Pyrogram's
        # iterator getting stuck on very large Telegram message IDs.
        for batch_start in range(start_id, end_id + 1, batch_size):
            if await is_cancelled(client, user, m, sts):
                await mark_pending_skipped()
                return

            batch_end = min(batch_start + batch_size - 1, end_id)
            message_ids = list(range(batch_start, batch_end + 1))

            try:
                messages = await asyncio.wait_for(
                    client.get_messages(source_chat, message_ids),
                    timeout=30
                )
            except asyncio.TimeoutError:
                if await is_cancelled(client, user, m, sts):
                    return
                await msg_edit(m, "<b>Telegram is taking too long to read the source messages. Retrying...</b>")
                try:
                    messages = await asyncio.wait_for(
                        client.get_messages(source_chat, message_ids),
                        timeout=30
                    )
                except asyncio.TimeoutError:
                    raise RuntimeError("Timed out while reading source messages")

            if not isinstance(messages, (list, tuple)):
                messages = [messages]

            for message in messages:
                if await is_cancelled(client, user, m, sts):
                    await mark_pending_skipped()
                    return

                pling += 1
                sts.add('fetched')
                await sts.persist(user)

                if message is None or getattr(message, 'empty', False) or getattr(message, 'service', False):
                    sts.add('deleted')
                    await sts.persist(user)
                    continue

                if not should_forward_message(message, disabled_filters, keywords=keywords,
                                              extensions=extensions, media_size=media_size):
                    sts.add('filtered')
                    await sts.persist(user)
                    continue

                if skip_duplicate:
                    file_id = get_message_file_id(message)
                    if file_id:
                        if file_id in seen_media:
                            sts.add('duplicate')
                            await sts.persist(user)
                            continue
                        seen_media.add(file_id)

                if forward_tag:
                    MSG.append(message.id)
                    remaining_to_process = sts.get('total') - sts.get('fetched')
                    if len(MSG) >= 100 or remaining_to_process <= 100:
                        await forward(client, MSG, m, sts, protect)
                        sts.add('total_files', len(MSG))
                        await sts.persist(user)
                        MSG = []
                else:
                    new_caption = await custom_caption(client, message, caption)
                    details = {
                        "msg_id": message.id,
                        "media": media(message),
                        "caption": new_caption,
                        'button': button,
                        "protect": protect
                    }
                    await copy(client, details, m, sts)
                    sts.add('total_files')
                    await sts.persist(user)
                    await asyncio.sleep(sleep)

                if pling % 10 == 0 or sts.get('fetched') == sts.get('total'):
                    await edit(m, 'Progressing', 10, sts)

        if MSG:
            if await is_cancelled(client, user, m, sts):
                await mark_pending_skipped()
                return
            await forward(client, MSG, m, sts, protect)
            sts.add('total_files', len(MSG))
            await sts.persist(user)
        await finish_job(client, user, m, sts)
    except asyncio.CancelledError:
        temp.CANCEL[user] = True
        # Count already-fetched but not-yet-sent batched messages as skipped.
        try:
            if MSG:
                sts.add('skip', len(MSG))
                await sts.persist(user)
                MSG = []
        except Exception:
            pass
        # Release the target-chat reservation as well as the user's task lock.
        # Otherwise a cancelled task can block the next task for this target.
        try:
            if sts.TO in temp.IS_FRWD_CHAT:
                temp.IS_FRWD_CHAT.remove(sts.TO)
        except (ValueError, AttributeError):
            pass
        try:
            await edit(m, "Cancelled", "cancelled", sts)
        except Exception:
            pass
        try:
            await send(client, user, "<b>❌ Forwarding Process Cancelled</b>")
        except Exception:
            pass
        await stop(client, user, remove_job=True)
        raise
    except Exception:
        logger.exception("Forwarding job failed for user %s", user)
        await safe_edit_progress(m, sts)
        await stop(client, user, remove_job=False)
    finally:
        task = temp.FORWARD_TASKS.get(user)
        if task is asyncio.current_task():
            temp.FORWARD_TASKS.pop(user, None)


async def resume_forwardings(bot):
    """Restore persisted jobs after startup without sending restart messages."""
    cursor = await db.get_all_frwd()
    async for job in cursor:
        try:
            user = int(job['user_id'])
            frwd_id = str(job.get('forward_id') or '')
            state = job.get('state') or {}
            message_id = job.get('message_id')
            message_chat_id = job.get('message_chat_id', user)
            if not frwd_id or not message_id or not state:
                # Old records from the pre-resume version cannot be safely resumed.
                await db.rmve_frwd(user)
                continue
            sts = STS(frwd_id)
            sts.data[frwd_id] = state
            sts.get(full=True)
            try:
                m = await bot.get_messages(message_chat_id, int(message_id))
            except Exception:
                await db.rmve_frwd(user)
                continue
            if not m:
                await db.rmve_frwd(user)
                continue
            if temp.lock.get(user):
                continue
            asyncio.create_task(run_forwarding(bot, user, frwd_id, m, sts, resume=True))
        except Exception:
            logger.exception("Could not restore a forwarding job")


async def safe_edit_progress(m, sts):
    try:
        await edit(m, 'Progressing', 10, sts)
    except Exception:
        pass


async def finish_job(client, user, m, sts):
    try:
        if sts.TO in temp.IS_FRWD_CHAT:
            temp.IS_FRWD_CHAT.remove(sts.TO)
    except ValueError:
        pass
    except Exception:
        pass
    await send(client, user, "<b>🎉 ғᴏʀᴡᴀʀᴅɪɴɢ ᴄᴏᴍᴘʟᴇᴛᴇᴅ</b>")
    await edit(m, 'Completed', "completed", sts)
    await stop(client, user, remove_job=True)


async def copy(bot, msg, m, sts):
   try:
     await bot.copy_message(
           chat_id=sts.get('TO'),
           from_chat_id=sts.get('FROM'),
           message_id=msg.get("msg_id"),
           caption=msg.get("caption"),
           reply_markup=msg.get('button'),
           protect_content=msg.get("protect"))
   except FloodWait as e:
     await edit(m, 'Progressing', e.value, sts)
     await asyncio.sleep(e.value)
     await edit(m, 'Progressing', 10, sts)
     await copy(bot, msg, m, sts)
   except Exception as e:
     logger.exception("Message copy failed: %s", e)
     sts.add('deleted')

        
async def forward(bot, msg, m, sts, protect):
   try:                             
     await bot.forward_messages(
           chat_id=sts.get('TO'),
           from_chat_id=sts.get('FROM'), 
           protect_content=protect,
           message_ids=msg)
   except FloodWait as e:
     await edit(m, 'Progressing', e.value, sts)
     await asyncio.sleep(e.value)
     await edit(m, 'Progressing', 10, sts)
     await forward(bot, msg, m, sts, protect)

PROGRESS = """
📈 Percetage: {0} %

♻️ Feched: {1}

♻️ Fowarded: {2}

♻️ Remaining: {3}

♻️ Stataus: {4}

⏳️ ETA: {5}

My Developer @Ajaytrams
"""

async def msg_edit(msg, text, button=None, wait=None):
    try:
        return await msg.edit(text, reply_markup=button)
    except MessageNotModified:
        pass 
    except FloodWait as e:
        if wait:
           await asyncio.sleep(e.value)
           return await msg_edit(msg, text, button, wait)
        
async def edit(msg, title, status, sts):
   i = sts.get(full=True)
   status = 'Forwarding' if status == 10 else f"Sleeping {status} s" if str(status).isnumeric() else status
   percentage = "{:.0f}".format(float(i.fetched)*100/float(i.total)) if int(i.total or 0) > 0 else "100"
   
   now = time.time()
   diff = int(now - i.start)
   speed = sts.divide(i.fetched, diff)
   elapsed_time = round(diff) * 1000
   time_to_completion = round(sts.divide(i.total - i.fetched, int(speed))) * 1000
   estimated_total_time = elapsed_time + time_to_completion  
   progress = "▰{0}{1}".format(
       ''.join(["▰" for i in range(math.floor(int(percentage) * 15/ 100))]),
       ''.join(["▱" for i in range(15 - math.floor(int(percentage) * 15 / 100))]))
   button = [[InlineKeyboardButton(f'{progress}', callback_data=f'fwrdstatus#{status}#{estimated_total_time}#{percentage}#{i.id}')]]
   estimated_total_time = TimeFormatter(milliseconds=estimated_total_time)
   estimated_total_time = estimated_total_time if estimated_total_time != '' else '0 s'

   text = TEXT.format(i.fetched, i.total_files, i.duplicate, i.deleted, i.skip, status, percentage, estimated_total_time, status)
   if status in ["cancelled", "completed"]:
      button.append(
         [InlineKeyboardButton('Support', url='https://t.me/+51tKt2LkwF9hN2U1'),
         InlineKeyboardButton('Updates', url='https://t.me/Aj_Flix_Hub')]
         )
   else:
      button.append([InlineKeyboardButton('• ᴄᴀɴᴄᴇʟ', 'terminate_frwd')])
   await msg_edit(msg, text, InlineKeyboardMarkup(button))
   
async def is_cancelled(client, user, msg, sts):
   if temp.CANCEL.get(user) == True:
      try:
         if sts.TO in temp.IS_FRWD_CHAT:
            temp.IS_FRWD_CHAT.remove(sts.TO)
      except (ValueError, AttributeError):
         pass
      await edit(msg, "Cancelled", "cancelled", sts)
      await send(client, user, "<b>❌ Forwarding Process Cancelled</b>")
      await stop(client, user, remove_job=True)
      return True
   return False

async def stop(client, user, remove_job=True):
   try:
      await client.stop()
   except Exception:
      pass
   if remove_job:
      await db.rmve_frwd(user)
   try:
      if temp.forwardings > 0:
         temp.forwardings -= 1
   except Exception:
      pass
   temp.lock[user] = False

async def send(bot, user, text):
   try:
      await bot.send_message(user, text=text)
   except:
      pass 
     
def message_type(msg):
  """Return the setting key corresponding to a Telegram message."""
  if getattr(msg, "poll", None):
    return "poll"
  for key in ("text", "document", "video", "photo", "audio",
              "voice", "animation", "sticker"):
    if getattr(msg, key, None) is not None:
      return key
  return None


def get_message_file_id(msg):
  """Return a stable Telegram file id for duplicate detection."""
  for key in ("document", "video", "photo", "audio", "voice",
              "animation", "sticker"):
    obj = getattr(msg, key, None)
    if obj is None:
      continue
    if key == "photo" and isinstance(obj, (list, tuple)):
      obj = obj[-1] if obj else None
    file_id = getattr(obj, "file_unique_id", None) or getattr(obj, "file_id", None)
    if file_id:
      return file_id
  return None


def should_forward_message(msg, disabled_filters, keywords=None,
                           extensions=None, media_size=None):
  """
  Check every forwarding filter.
  disabled_filters contains keys that are OFF in Settings.
  """
  msg_type = message_type(msg)

  # Known message types are controlled by the matching toggle.
  if msg_type in disabled_filters:
    return False

  # If a media type is configured but Telegram returned an unknown type,
  # don't accidentally treat it as an enabled file type.
  if msg_type is None:
    return False

  # Keyword/extension/size settings apply to files/media with a filename.
  media_obj = None
  for key in ("document", "video", "audio", "voice", "animation", "photo"):
    obj = getattr(msg, key, None)
    if obj is not None:
      if key == "photo" and isinstance(obj, (list, tuple)):
        obj = obj[-1] if obj else None
      media_obj = obj
      break

  if media_obj is not None:
    file_name = str(getattr(media_obj, "file_name", "") or "")
    lower_name = file_name.lower()

    if keywords and not any(word in lower_name for word in keywords):
      return False

    if extensions:
      ext = lower_name.rsplit(".", 1)[-1] if "." in lower_name else ""
      if ext in extensions:
        return False

    if media_size and getattr(media_obj, "file_size", None) is not None:
      limit_mb, mode = media_size
      try:
        limit_bytes = float(limit_mb) * 1024 * 1024
        size_bytes = float(media_obj.file_size)
        if mode is True and size_bytes <= limit_bytes:
          return False
        if mode is False and size_bytes >= limit_bytes:
          return False
        if mode is None and size_bytes != limit_bytes:
          return False
      except (TypeError, ValueError):
        pass

  return True


LANG_MAP = {
  "tam": "Tamil", "eng": "English", "hin": "Hindi", "tel": "Telugu", "mal": "Malayalam",
  "kan": "Kannada", "ben": "Bengali", "mar": "Marathi", "pun": "Punjabi", "kor": "Korean",
  "jap": "Japanese", "jpn": "Japanese", "chi": "Chinese", "zho": "Chinese", "spa": "Spanish",
  "fre": "French", "fra": "French", "ger": "German", "deu": "German", "rus": "Russian",
  "ara": "Arabic", "tha": "Thai", "urd": "Urdu", "ita": "Italian", "por": "Portuguese",
  "tur": "Turkish", "ind": "Indonesian", "vie": "Vietnamese",
}
LANG_WORDS = set(LANG_MAP.values()) | {"Multi"}

def _clean(text):
  return re.sub(r"\s+", " ", text).strip(" ,;|-")

def _labelled(plain, label):
  """Whole value of a 'Label : ...' line, even if the list wraps onto more lines."""
  m = re.search(label + r"\s*:\s*(.*?)(?:\n\s*\n|\n[^\n:]{0,40}:|\Z)", plain, re.I | re.S)
  return _clean(m.group(1)) if m else ""

def _audio_from_name(file_name):
  langs = []
  for group in re.findall(r"[\[(]([^\])]+)[\])]", file_name):
    for tok in re.split(r"[+,&/|]", group):
      tok = tok.strip()
      full = LANG_MAP.get(tok.lower()[:3], tok) if tok.lower()[:3] in LANG_MAP and len(tok) <= 3 else tok
      if full.capitalize() in LANG_WORDS or full in LANG_WORDS:
        full = full.capitalize()
        if full not in langs:
          langs.append(full)
  return ", ".join(langs)

class _SafeDict(dict):
  """Unknown {placeholders} stay as-is instead of raising KeyError."""
  def __missing__(self, key):
    return "{" + key + "}"



def caption_fields(msg):
  """Get the complete filename from the original caption when available."""
  media_obj = getattr(msg, msg.media.value, None) if msg.media else None
  file_name = str(getattr(media_obj, "file_name", "") or "")
  file_size = getattr(media_obj, "file_size", 0) or 0
  duration = getattr(media_obj, "duration", 0) or 0
  plain = msg.caption or ""
  html = msg.caption.html if msg.caption else ""

  # Prefer the full filename written in the first original caption line.
  # Read the complete filename from the first caption paragraph.
  first_paragraph = plain.split("\n\n", 1)[0]
  title_line = re.sub(r"\s+", " ", first_paragraph).strip(" -*_`\t\r\n")

  media_ext = re.compile(
      r"\.(mkv|mp4|avi|mov|m4v|webm|mp3|m4a|flac|pdf|zip|rar|7z)$",
      re.I
  )

  if title_line and media_ext.search(title_line):
      if len(title_line) > len(file_name):
          file_name = title_line
  title_line = title_line.strip(" -*_`")
  media_ext = re.compile(
      r"\.(mkv|mp4|avi|mov|m4v|webm|mp3|m4a|flac|pdf|zip|rar|7z)$",
      re.I
  )

  if title_line and media_ext.search(title_line):
    if len(title_line) > len(file_name):
      file_name = title_line

  name, _, ext = file_name.rpartition(".")
  if not name:
    name, ext = file_name, ""

  quality_pattern = (
      r"(?<![A-Za-z0-9])"
      r"(2160p|1440p|1080p|720p|576p|540p|480p|360p|240p|4k|uhd|fhd|hd)"
      r"(?![A-Za-z0-9])"
  )
  quality = re.search(quality_pattern, file_name + "\n" + plain, re.I)
  year = re.search(r"\((19|20)\d{2}\)", file_name + "\n" + plain)
  year = year.group(0).strip("()") if year else ""
  episode = re.search(r"(S\d{1,2}\s*E\d{1,3}|E\d{1,3})", file_name, re.I)

  audio = _labelled(plain, r"Audios?") or _audio_from_name(file_name)
  subs = _labelled(plain, r"Sub(?:title)?s?")

  return {
    "filename": file_name,
    "name": name,
    "ext": ext,
    "size": get_size(file_size) if file_size else "",
    "quality": quality.group(1) if quality else "N/A",
    "audio": audio or "N/A",
    "subtitles": subs or "N/A",
    "year": year,
    "episode": episode.group(1).upper().replace(" ", "") if episode else "",
    "duration": "%d:%02d" % divmod(int(duration), 60) if duration else "",
    "caption": html,
  }



# Metadata extraction from the actual media streams (FFprobe).
_ISO_LANG = {
    "tam": "Tamil", "ta": "Tamil", "eng": "English", "en": "English",
    "mal": "Malayalam", "ml": "Malayalam", "tel": "Telugu", "te": "Telugu",
    "hin": "Hindi", "hi": "Hindi", "kan": "Kannada", "kn": "Kannada",
    "kor": "Korean", "ko": "Korean", "jpn": "Japanese", "ja": "Japanese",
    "chi": "Chinese", "zho": "Chinese", "zh": "Chinese", "ara": "Arabic", "ar": "Arabic",
    "spa": "Spanish", "es": "Spanish", "fra": "French", "fre": "French", "fr": "French",
    "deu": "German", "ger": "German", "de": "German", "ita": "Italian", "it": "Italian",
    "rus": "Russian", "ru": "Russian", "tha": "Thai", "th": "Thai", "ind": "Indonesian", "id": "Indonesian",
    "vie": "Vietnamese", "vi": "Vietnamese", "por": "Portuguese", "pt": "Portuguese",
    "tur": "Turkish", "tr": "Turkish", "nld": "Dutch", "dut": "Dutch", "nl": "Dutch",
    "pol": "Polish", "pl": "Polish", "swe": "Swedish", "sv": "Swedish", "dan": "Danish", "da": "Danish",
    "nor": "Norwegian", "no": "Norwegian", "fin": "Finnish", "fi": "Finnish", "heb": "Hebrew", "he": "Hebrew",
    "ell": "Greek", "gre": "Greek", "el": "Greek", "ces": "Czech", "cze": "Czech", "cs": "Czech",
    "hun": "Hungarian", "hu": "Hungarian", "ron": "Romanian", "rum": "Romanian", "ro": "Romanian",
    "ukr": "Ukrainian", "uk": "Ukrainian", "hrv": "Croatian", "hr": "Croatian", "bul": "Bulgarian", "bg": "Bulgarian",
    "fil": "Filipino", "tl": "Filipino", "msa": "Malay", "may": "Malay", "ms": "Malay",
    "isl": "Icelandic", "ice": "Icelandic", "is": "Icelandic", "cat": "Catalan", "ca": "Catalan",
    "und": "", "unknown": ""
}

def _lang_name(code, tags=None):
    tags = tags or {}
    code = (code or tags.get("language") or "").strip().lower()
    if code in _ISO_LANG:
        return _ISO_LANG[code]
    # Fall back to human-readable track title only if it appears to name a language.
    title = (tags.get("title") or "").strip()
    for name in set(LANG_MAP.values()) | set(_ISO_LANG.values()):
        if name and re.search(r"(?<![A-Za-z])" + re.escape(name) + r"(?![A-Za-z])", title, re.I):
            return name
    return ""

PROBE_HEAD_MB = int(os.environ.get("PROBE_HEAD_MB", "8"))        # first N MB read for track info
PROBE_FULL_MAX_MB = int(os.environ.get("PROBE_FULL_MAX_MB", "200"))  # full download fallback limit


def _fmt_duration(seconds):
    try:
        seconds = int(float(seconds))
    except (TypeError, ValueError):
        return ""
    if seconds <= 0:
        return ""
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


async def _ffprobe_json(path):
    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", path,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=90)
    if proc.returncode != 0:
        return {}
    return json.loads(stdout.decode("utf-8", "replace"))


async def _download_head(client, msg, path, mb):
    """Download only the first `mb` MB of the media (track info lives in the header)."""
    with open(path, "wb") as f:
        async for chunk in client.stream_media(msg, limit=mb):
            f.write(chunk)


async def _probe_media(client, msg):
    """
    Read real stream metadata (audio/subtitle languages, quality, codecs).
    Only the first few MB are downloaded; the whole file is fetched only if the
    header was not enough AND the file is small. Failures return an empty dict.
    """
    try:
        media_obj = getattr(msg, msg.media.value, None) if msg.media else None
        file_size = int(getattr(media_obj, "file_size", 0) or 0)
        with tempfile.TemporaryDirectory(prefix="botprobe_") as td:
            info = {}
            head_path = os.path.join(td, "head.bin")
            try:
                await _download_head(client, msg, head_path, PROBE_HEAD_MB)
                info = await _ffprobe_json(head_path)
            except Exception:
                logger.warning("Partial probe failed, trying fallback", exc_info=True)
                info = {}
            if not info.get("streams"):
                if file_size and file_size > PROBE_FULL_MAX_MB * 1024 * 1024:
                    return {}
                downloaded = await client.download_media(msg, file_name=td + os.sep)
                if not downloaded or not os.path.isfile(downloaded):
                    return {}
                info = await _ffprobe_json(downloaded)
            streams = info.get("streams", [])
            videos = [x for x in streams if x.get("codec_type") == "video"
                      and not (x.get("disposition") or {}).get("attached_pic")]
            audios = [x for x in streams if x.get("codec_type") == "audio"]
            subs = [x for x in streams if x.get("codec_type") == "subtitle"]
            video = videos[0] if videos else {}
            height = int(video.get("height") or 0)
            width = int(video.get("width") or 0)
            quality = "N/A"
            if height >= 2160 or width >= 3840: quality = "2160p"
            elif height >= 1080 or width >= 1900: quality = "1080p"
            elif height >= 720 or width >= 1270: quality = "720p"
            elif height >= 480: quality = "480p"
            elif height: quality = f"{height}p"

            def track_languages(tracks):
                values = []
                for track in tracks:
                    tags = track.get("tags") or {}
                    lang = _lang_name(tags.get("language"), tags)
                    if lang and lang not in values:
                        values.append(lang)
                if values:
                    return ", ".join(values)
                return "Unknown language" if tracks else "N/A"

            subtitle_value = track_languages(subs)
            if subs and subtitle_value == "Unknown language":
                subtitle_value = "Available (language unknown)"
            return {
                "quality": quality,
                "audio": track_languages(audios),
                "subtitles": subtitle_value,
                "resolution": f"{width}x{height}" if width and height else "",
                "video_codec": (video.get("codec_name") or "").upper(),
                "audio_codec": (audios[0].get("codec_name") or "").upper() if audios else "",
            }
    except Exception:
        logger.exception("FFprobe metadata extraction failed")
        return {}


def _clean_media_title(filename):
    """Clean release noise while retaining the full movie/episode title."""
    stem = os.path.splitext(str(filename or ""))[0]
    stem = re.sub(r"^@[A-Za-z0-9_]{2,}\s*", "", stem)
    # Remove known uploader suffixes and bracketed language/technical tags.
    stem = re.sub(r"-[A-Za-z0-9_]{3,}(?:Bot|TV|Team)$", "", stem, flags=re.I)
    stem = re.sub(r"\[[^\]]*\]", " ", stem)
    noise = (
        r"2160p|1440p|1080p|720p|576p|540p|480p|360p|240p|4K|UHD|FHD|HD|"
        r"WEB[- ]?DL|WEBRip|HDRip|BR[- ]?Rip|BluRay|BDRip|DVDRip|CAMRip|"
        r"x264|x265|HEVC|H\.?264|H\.?265|AAC(?:\d(?:\.\d)?(?:\.\d)?)?|"
        r"AC3|DDP|DTS|ESub|E-Sub|EngSub|MSub|MultiSub|HS|AMZN|NF|DSNP|"
        r"Tamil|Telugu|Malayalam|Hindi|Kannada|English|Multi|Dub|Sub|TRUE|"
        r"Tam|Tel|Mal|Hin|Kan|Eng|\d+(?:\.\d+)?\s*(?:MB|GB)"
    )
    stem = re.sub(r"\b(?:" + noise + r")\b", " ", stem, flags=re.I)
    stem = re.sub(r"[._]+", " ", stem)
    stem = re.sub(r"\s*[-–]+\s*$", "", stem)
    return _clean(stem)

CAPTION_LIMIT = 1024

def _update_caption_metadata(original_html, fields):
  """Update existing metadata lines or append missing ones, preserving other caption text."""
  caption = original_html or ""
  values = (("Name", fields.get("name", "")),
            ("Size", fields.get("size", "")),
            ("Quality", fields.get("quality", "N/A")),
            ("Audio", fields.get("audio", "N/A")),
            ("Subtitles", fields.get("subtitles", "N/A")))
  for label, value in values:
    pattern = re.compile(r"(?im)(^|\n)([^\n]*\b" + label + r"\s*:\s*)([^\n]*)")
    if pattern.search(caption):
      caption = pattern.sub(lambda m: m.group(1) + m.group(2) + value, caption, count=1)
    else:
      line = f"{label}: {value}"
      candidate = (caption.rstrip() + "\n" + line).strip() if caption else line
      if len(candidate) <= CAPTION_LIMIT:
        caption = candidate
  if len(caption) > CAPTION_LIMIT:
    return original_html or None
  return caption or None

def _is_unknown(value):
  return value in (None, "", "N/A", "Unknown language", "Available (language unknown)")


async def custom_caption(client, msg, caption):
  if msg.media and (msg.video or msg.document or msg.audio or msg.photo):
    fields = caption_fields(msg)
    full_filename = fields.get("filename", "")
    # Telegram's own duration is exact (a partial download can't give it).
    media_obj = getattr(msg, msg.media.value, None)
    fields["duration"] = _fmt_duration(getattr(media_obj, "duration", 0)) or fields.get("duration", "")
    fields.update({"resolution": "", "video_codec": "", "audio_codec": ""})
    # Probe video/document tracks even without a custom template so metadata is automatic.
    if msg.video or msg.document:
      probe = await _probe_media(client, msg)
      for key, value in probe.items():
        # Real stream data wins, but an "unknown" probe result must not
        # overwrite a language already found in the caption / file name.
        if value in (None, ""):
          continue
        if _is_unknown(value) and not _is_unknown(fields.get(key)):
          continue
        fields[key] = value
    fields["audio"] = fields.get("audio") or _audio_from_name(full_filename) or "N/A"
    fields["subtitles"] = fields.get("subtitles") or "N/A"
    # {filename} = FULL original name with extension, {name} = full name without
    # extension, {title} = cleaned title (release tags removed).
    ext = fields.get("ext", "")
    fields["title"] = _clean_media_title(full_filename)
    fields["filename"] = full_filename
    fields["name"] = full_filename[: -(len(ext) + 1)] if ext and full_filename.lower().endswith("." + ext.lower()) else full_filename
    if caption:
      try:
        text = caption.format_map(_SafeDict(fields))
        if len(text) > CAPTION_LIMIT:
          fields["caption"] = ""
          text = caption.format_map(_SafeDict(fields))
        if len(text) > CAPTION_LIMIT:
          text = "<b>%s</b>" % fields["filename"]
        return text
      except (ValueError, IndexError):
        return caption
    # No custom template: keep the source caption, but auto-fill/append metadata.
    original = msg.caption.html if msg.caption else ""
    return _update_caption_metadata(original, fields)
  return None

def get_size(size):
  units = ["Bytes", "KB", "MB", "GB", "TB", "PB", "EB"]
  size = float(size)
  i = 0
  while size >= 1024.0 and i < len(units) - 1:
     i += 1
     size /= 1024.0
  return "%.2f %s" % (size, units[i])

def media(msg):
  if msg.media:
     media = getattr(msg, msg.media.value, None)
     if media:
        return getattr(media, 'file_id', None)
  return None 

def TimeFormatter(milliseconds: int) -> str:
    seconds, milliseconds = divmod(int(milliseconds), 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    tmp = ((str(days) + "d, ") if days else "") + \
        ((str(hours) + "h, ") if hours else "") + \
        ((str(minutes) + "m, ") if minutes else "") + \
        ((str(seconds) + "s, ") if seconds else "") + \
        ((str(milliseconds) + "ms, ") if milliseconds else "")
    return tmp[:-2]

def retry_btn(id):
    return InlineKeyboardMarkup([[InlineKeyboardButton('♻️ RETRY ♻️', f"start_public_{id}")]])

@Client.on_callback_query(filters.regex(r'^terminate_frwd$'))
async def terminate_frwding(bot, m):
    user_id = m.from_user.id
    temp.CANCEL[user_id] = True
    await m.answer("Cancel requested; the current message will finish first.", show_alert=False)
          
@Client.on_callback_query(filters.regex(r'^fwrdstatus'))
async def status_msg(bot, msg):
    try:
       parts = msg.data.split("#")
       if len(parts) != 5:
          return await msg.answer("Status is temporarily unavailable.", show_alert=True)
       _, status, est_time, percentage, frwd_id = parts
       sts = STS(frwd_id)
       if not sts.verify():
          await sts.load()
       if not sts.verify():
          return await msg.answer("Status is temporarily unavailable.", show_alert=True)
       fetched = int(sts.get('fetched') or 0)
       forwarded = int(sts.get('total_files') or 0)
       remaining = max(0, int(sts.get('total') or fetched) - fetched)
       est_time = TimeFormatter(milliseconds=est_time)
       est_time = est_time if (est_time != '' or status not in ['completed', 'cancelled']) else '0 s'
       return await msg.answer(PROGRESS.format(percentage, fetched, forwarded, remaining, status, est_time), show_alert=True)
    except Exception:
       return await msg.answer("Status is temporarily unavailable.", show_alert=True)
      
@Client.on_callback_query(filters.regex(r'^close_btn$'))
async def close(bot, update):
    await update.answer()
    await update.message.delete()
