#!/usr/bin/env python3
"""بوت تيليجرام لتحليل مباريات اليوم وإرسال توقعات يومية.

- يجلب مباريات اليوم من football-data.org
- يحلل كل مباراة بالذكاء الاصطناعي: Gemini (مجاني) أو Claude (الشكل الأخير + المواجهات المباشرة)
- يرسل التوصيات يوميًا لكل المشتركين

لا يحتاج أي مكتبة خارجية: Python 3.9+ فقط.
"""

import json
import logging
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
except ImportError:  # Python < 3.9
    ZoneInfo = None

BASE = Path(__file__).resolve().parent


# ---------------------------------------------------------------- الإعدادات
def load_env(path: Path) -> None:
    """يقرأ ملف .env بسيط (KEY=VALUE) دون مكتبات."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_env(BASE / ".env")


def env(name, default=""):
    """يقرأ متغير بيئة ويحذف المسافات والأسطر الزائدة (تدخل أحيانًا عند اللصق)."""
    return os.environ.get(name, default).strip()


TELEGRAM_TOKEN = env("TELEGRAM_BOT_TOKEN", "")
FOOTBALL_KEY = env("FOOTBALL_DATA_API_KEY", "")
GEMINI_KEY = env("GEMINI_API_KEY", "")
GEMINI_MODEL = env("GEMINI_MODEL", "")  # فارغ = اختيار تلقائي لأحدث نموذج flash
ANTHROPIC_KEY = env("ANTHROPIC_API_KEY", "")
CLAUDE_MODEL = env("CLAUDE_MODEL", "claude-sonnet-5-5")
TIMEZONE = env("TIMEZONE", "Africa/Casablanca")
SEND_HOUR = int(env("SEND_HOUR", "9"))
MAX_MATCHES = int(env("MAX_MATCHES", "6"))

STATE_FILE = BASE / "state.json"
CACHE_DIR = BASE / "cache"

DISCLAIMER = "⚠️ هذه توقعات تقديرية للمعلومة فقط، وليست مضمونة ولا نصيحة للمراهنة."

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
)
log = logging.getLogger("football-bot")


def get_tz():
    if ZoneInfo is not None:
        try:
            return ZoneInfo(TIMEZONE)
        except Exception:
            log.warning("المنطقة الزمنية %s غير متاحة، سيتم استعمال UTC", TIMEZONE)
    return timezone.utc


TZ = get_tz()


# ------------------------------------------------------------------- HTTP
def http_json(url, *, method="GET", headers=None, body=None, timeout=60):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        # لا نطبع الرابط كاملًا حتى لا يظهر التوكن في السجلات
        host = urllib.parse.urlsplit(url).netloc
        raise RuntimeError(f"HTTP {e.code} من {host}: {detail}") from None


# --------------------------------------------------------------- تيليجرام
def tg(method, **params):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{method}"
    res = http_json(url, method="POST", body=params, timeout=70)
    if not res.get("ok"):
        raise RuntimeError(f"خطأ من تيليجرام: {res}")
    return res["result"]


def send_text(chat_id, text):
    """يرسل نصًا طويلًا مقسمًا على رسائل لا تتجاوز حد تيليجرام."""
    limit = 4000
    chunks, current = [], ""
    for line in text.split("\n"):
        if len(current) + len(line) + 1 > limit:
            chunks.append(current)
            current = ""
        current += line + "\n"
    if current.strip():
        chunks.append(current)
    for chunk in chunks:
        tg("sendMessage", chat_id=chat_id, text=chunk.rstrip())


# ------------------------------------------------------ الحالة (المشتركون)
_state_lock = threading.Lock()


def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            log.warning("تعذر قراءة state.json، سيتم البدء من جديد")
    return {"subscribers": [], "last_sent": ""}


def save_state(state):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


def set_subscribed(chat_id, subscribed):
    with _state_lock:
        state = load_state()
        subs = set(state["subscribers"])
        changed = (chat_id in subs) != subscribed
        if subscribed:
            subs.add(chat_id)
        else:
            subs.discard(chat_id)
        state["subscribers"] = sorted(subs)
        save_state(state)
        return changed


# ---------------------------------------------------------- football-data
_fd_lock = threading.Lock()
_fd_last = 0.0


def fd(path, **params):
    """طلب إلى football-data.org مع احترام حد 10 طلبات في الدقيقة."""
    global _fd_last
    with _fd_lock:
        wait = 6.5 - (time.monotonic() - _fd_last)
        if wait > 0:
            time.sleep(wait)
        _fd_last = time.monotonic()
    url = "https://api.football-data.org/v4" + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    return http_json(url, headers={"X-Auth-Token": FOOTBALL_KEY})


def parse_utc(s):
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def todays_matches(day):
    """مباريات يوم محدد (بتوقيت المستخدم)، مرتبة حسب الوقت."""
    d0 = day.isoformat()
    d1 = (day + timedelta(days=1)).isoformat()
    data = fd("/matches", dateFrom=d0, dateTo=d1)
    out = []
    for m in data.get("matches", []):
        local = parse_utc(m["utcDate"]).astimezone(TZ)
        if local.date() != day:
            continue
        if m.get("status") in ("CANCELLED", "POSTPONED"):
            continue
        m["_local"] = local
        out.append(m)
    out.sort(key=lambda m: m["_local"])
    return out


def summarize_results(matches, team_id=None):
    """يلخص مباريات سابقة: النتائج والأهداف. team_id لحساب فوز/تعادل/خسارة فريق معين."""
    lines, form, gf, ga = [], "", 0, 0
    for m in matches:
        ft = (m.get("score") or {}).get("fullTime") or {}
        h, a = ft.get("home"), ft.get("away")
        if h is None or a is None:
            continue
        lines.append(f"{m['homeTeam']['name']} {h}-{a} {m['awayTeam']['name']}")
        if team_id is not None:
            is_home = m["homeTeam"]["id"] == team_id
            mine, theirs = (h, a) if is_home else (a, h)
            gf += mine
            ga += theirs
            form += "W" if mine > theirs else "D" if mine == theirs else "L"
    res = {"results": lines}
    if team_id is not None:
        res.update({"form_last_matches": form, "goals_for": gf, "goals_against": ga})
    return res


def team_form(team_id):
    try:
        data = fd(f"/teams/{team_id}/matches", status="FINISHED", limit=5)
        return summarize_results(data.get("matches", [])[-5:], team_id)
    except Exception as e:
        log.warning("تعذر جلب شكل الفريق %s: %s", team_id, e)
        return {"note": "البيانات غير متاحة"}


def head_to_head(match_id):
    try:
        data = fd(f"/matches/{match_id}/head2head", limit=5)
        return summarize_results(data.get("matches", []))
    except Exception as e:
        log.warning("تعذر جلب المواجهات المباشرة %s: %s", match_id, e)
        return {"note": "البيانات غير متاحة"}


# ------------------------------------------------------------- تحليل Claude
SYSTEM_PROMPT = (
    "أنت محلل كرة قدم حذر ودقيق. تعتمد فقط على البيانات المعطاة لك ولا تخترع "
    "أي معلومة. إذا لم تتوفر بيانات الإصابات فاذكر أنها غير متوفرة ولا تخمّن "
    "أسماء مصابين. ثقتك تقديرية ومتحفظة (غالبًا بين 35 و 75)، فكرة القدم "
    "لا يمكن التنبؤ بها بشكل مؤكد. أجب بـ JSON فقط دون أي نص خارجه."
)

JSON_SCHEMA_HINT = """أعد JSON بهذا الشكل بالضبط:
{
  "winner": "1" أو "X" أو "2",   // 1 = فوز صاحب الأرض، 2 = فوز الضيف، X = تعادل
  "winner_confidence": رقم 0-100,
  "goals": "over" أو "under",      // أكثر أو أقل من 2.5 هدف
  "goals_confidence": رقم 0-100,
  "btts": "yes" أو "no",           // هل يسجل الفريقان
  "btts_confidence": رقم 0-100,
  "overall_confidence": رقم 0-100,
  "analysis": "تحليل من جملتين إلى 4 جمل بالعربية، يذكر الشكل الأخير والمواجهات المباشرة ويوضح حدود البيانات"
}"""


def _extract_json(text):
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("رد الذكاء الاصطناعي لا يحتوي على JSON")
    return json.loads(text[start : end + 1])


_gemini_models_cache = []
_gemini_bad = set()  # نماذج فشلت (ضغط/انتهاء مهلة) أثناء هذا التشغيل


def list_gemini_models():
    """يسأل Google عن النماذج المتاحة ويرتبها: الأحدث أولًا، ثم الأقدم، وأخيرًا نماذج lite.

    الترتيب مهم لأن النموذج الأحدث يكون أحيانًا مزدحمًا (خطأ 503)،
    فننتقل تلقائيًا إلى التالي بدل أن نفشل.
    """
    global _gemini_models_cache
    if GEMINI_MODEL:
        return [GEMINI_MODEL]
    if _gemini_models_cache:
        return _gemini_models_cache
    import re

    data = http_json(
        "https://generativelanguage.googleapis.com/v1beta/models?pageSize=200",
        headers={"x-goog-api-key": GEMINI_KEY},
    )
    bad = ("image", "tts", "live", "audio", "thinking", "exp", "preview",
           "vision", "embedding", "robotics", "computer", "learnlm", "latest")
    regular, lite = [], []
    for m in data.get("models", []):
        name = m.get("name", "").replace("models/", "")
        if "generateContent" not in m.get("supportedGenerationMethods", []):
            continue
        if not name.startswith("gemini-") or "flash" not in name:
            continue
        if any(x in name for x in bad):
            continue
        ver = re.match(r"gemini-(\d+(?:\.\d+)?)", name)
        key = (float(ver.group(1)) if ver else 0, -len(name))
        (lite if "lite" in name else regular).append((key, name))
    ordered = [n for _, n in sorted(regular, reverse=True)] + [
        n for _, n in sorted(lite, reverse=True)
    ]
    if not ordered:
        raise RuntimeError("لم أجد نموذج Gemini مناسبًا لهذا المفتاح")
    _gemini_models_cache = ordered
    log.info("نماذج Gemini المتاحة بالترتيب: %s", ", ".join(ordered))
    return ordered


def _ask_gemini(prompt):
    last_err = None
    models = list_gemini_models()
    for model in models:
        if model in _gemini_bad:
            continue
        try:
            res = http_json(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                method="POST",
                headers={"x-goog-api-key": GEMINI_KEY},
                body={
                    "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
                    "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                    "generationConfig": {"temperature": 0.3},
                },
                timeout=45,
            )
            parts = ((res.get("candidates") or [{}])[0].get("content") or {}).get("parts", [])
            result = _extract_json("".join(p.get("text", "") for p in parts))
            log.info("تم التحليل بالنموذج %s", model)
            return result
        except Exception as e:
            last_err = e
            _gemini_bad.add(model)
            log.warning("النموذج %s فشل (%s)، سأجرب التالي", model, str(e)[:80])
    _gemini_bad.clear()  # نعيد المحاولة من جديد في المرة القادمة
    raise RuntimeError(f"فشلت كل نماذج Gemini: {last_err}")


def ask_ai(match_info):
    """يحلل المباراة بـ Gemini (مجاني) إن وُجد مفتاحه، وإلا بـ Claude."""
    prompt = (
        "حلل هذه المباراة وأعطني التوقعات.\n\n"
        + json.dumps(match_info, ensure_ascii=False, indent=2)
        + "\n\n"
        + JSON_SCHEMA_HINT
    )
    if GEMINI_KEY:
        return _ask_gemini(prompt)

    res = http_json(
        "https://api.anthropic.com/v1/messages",
        method="POST",
        headers={"x-api-key": ANTHROPIC_KEY, "anthropic-version": "2023-06-01"},
        body={
            "model": CLAUDE_MODEL,
            "max_tokens": 900,
            "system": SYSTEM_PROMPT,
            "messages": [{"role": "user", "content": prompt}],
        },
    )
    return _extract_json(
        "".join(b.get("text", "") for b in res.get("content", []) if b.get("type") == "text")
    )


ask_claude = ask_ai  # للتوافق


def pct(value):
    try:
        return max(0, min(100, int(round(float(value)))))
    except (TypeError, ValueError):
        return 0


def format_match(m, ai):
    home, away = m["homeTeam"]["name"], m["awayTeam"]["name"]
    comp = (m.get("competition") or {}).get("name", "")
    hhmm = m["_local"].strftime("%H:%M")

    winner = str(ai.get("winner", "")).upper()
    winner_txt = {"1": f"فوز {home}", "2": f"فوز {away}", "X": "تعادل"}.get(
        winner, "غير محدد"
    )
    goals_txt = "أكثر من 2.5 هدف" if ai.get("goals") == "over" else "أقل من 2.5 هدف"
    btts_txt = "نعم" if ai.get("btts") == "yes" else "لا"

    return (
        f"⚽ {home} 🆚 {away}\n"
        f"🏆 {comp}  |  🕘 {hhmm}\n\n"
        f"📊 التحليل:\n{ai.get('analysis', 'لا يوجد تحليل')}\n\n"
        f"🎯 التوقعات:\n"
        f"• النتيجة: {winner_txt} ({pct(ai.get('winner_confidence'))}%)\n"
        f"• الأهداف: {goals_txt} ({pct(ai.get('goals_confidence'))}%)\n"
        f"• الفريقان يسجلان: {btts_txt} ({pct(ai.get('btts_confidence'))}%)\n"
        f"🔒 نسبة الثقة التقديرية: {pct(ai.get('overall_confidence'))}%"
    )


def format_schedule(matches):
    lines = ["📅 مباريات اليوم:"]
    for m in matches:
        comp = (m.get("competition") or {}).get("name", "")
        lines.append(
            f"🕘 {m['_local'].strftime('%H:%M')}  {m['homeTeam']['name']} 🆚 "
            f"{m['awayTeam']['name']}  ({comp})"
        )
    return "\n".join(lines)


# ----------------------------------------------------------- تقرير اليوم
_build_lock = threading.Lock()


def build_daily(day):
    """يرجع قائمة رسائل جاهزة لليوم، ويحفظها مؤقتًا حتى لا نكرر التحليل."""
    CACHE_DIR.mkdir(exist_ok=True)
    cache_file = CACHE_DIR / f"{day.isoformat()}.json"
    with _build_lock:
        if cache_file.exists():
            return json.loads(cache_file.read_text(encoding="utf-8"))

        matches = todays_matches(day)
        if not matches:
            messages = ["لا توجد مباريات في البطولات المتاحة اليوم."]
        else:
            messages = [format_schedule(matches)]
            analyzed = 0
            for m in matches[:MAX_MATCHES]:
                info = {
                    "competition": (m.get("competition") or {}).get("name"),
                    "home_team": m["homeTeam"]["name"],
                    "away_team": m["awayTeam"]["name"],
                    "kickoff_local": m["_local"].strftime("%Y-%m-%d %H:%M"),
                    "home_recent_form": team_form(m["homeTeam"]["id"]),
                    "away_recent_form": team_form(m["awayTeam"]["id"]),
                    "head_to_head": head_to_head(m["id"]),
                    "injuries": "غير متوفرة في مصدر البيانات",
                }
                for attempt in range(1, 4):
                    try:
                        messages.append(format_match(m, ask_ai(info)))
                        analyzed += 1
                        break
                    except Exception as e:
                        log.error(
                            "فشل تحليل %s (محاولة %d/3): %s",
                            m["homeTeam"]["name"], attempt, e,
                        )
                        if attempt < 3:
                            time.sleep(15 * attempt)
            if analyzed == 0:
                messages.append("⚠️ تعذر تحليل المباريات اليوم، سأحاول مجددًا لاحقًا.")
            elif analyzed < len(matches):
                messages.append(
                    f"ℹ️ تم تحليل {analyzed} مباريات فقط من أصل {len(matches)}."
                )
            messages.append(DISCLAIMER)

        # لا نحفظ التقرير إن لم يُنتج أي تحليل (حتى نعيد المحاولة لاحقًا)
        if not matches or analyzed > 0:
            cache_file.write_text(
                json.dumps(messages, ensure_ascii=False), encoding="utf-8"
            )
        return messages


def broadcast_daily():
    day = datetime.now(TZ).date()
    messages = build_daily(day)
    with _state_lock:
        subscribers = load_state()["subscribers"]
    for chat_id in subscribers:
        try:
            for msg in messages:
                send_text(chat_id, msg)
        except Exception as e:
            log.warning("تعذر الإرسال إلى %s: %s", chat_id, e)


def scheduler():
    """يرسل التقرير مرة واحدة يوميًا بعد الساعة SEND_HOUR."""
    while True:
        try:
            now = datetime.now(TZ)
            today = now.date().isoformat()
            with _state_lock:
                last_sent = load_state().get("last_sent")
            if now.hour >= SEND_HOUR and last_sent != today:
                log.info("بدء الإرسال اليومي")
                broadcast_daily()
                with _state_lock:
                    state = load_state()
                    state["last_sent"] = today
                    save_state(state)
        except Exception as e:
            log.error("خطأ في المجدول: %s", e)
            time.sleep(300)
        time.sleep(30)


# ------------------------------------------------------------------ الأوامر
WELCOME = (
    "مرحبًا 👋 أنا بوت توقعات كرة القدم.\n\n"
    "سأرسل لك كل يوم مباريات اليوم مع تحليل بالذكاء الاصطناعي وتوقعات "
    "(الفائز، أكثر/أقل من 2.5 هدف، هل يسجل الفريقان، ونسبة الثقة).\n\n"
    "/today ← تحليل اليوم الآن\n"
    "/stop ← إيقاف الإرسال اليومي\n"
    "/start ← إعادة تفعيل الإرسال\n\n" + DISCLAIMER
)


def run_today(chat_id):
    try:
        send_text(chat_id, "⏳ جاري تحليل مباريات اليوم، قد يستغرق دقيقة أو أكثر...")
        for msg in build_daily(datetime.now(TZ).date()):
            send_text(chat_id, msg)
    except Exception as e:
        log.error("خطأ في /today: %s", e)
        send_text(chat_id, "حدث خطأ أثناء التحليل، حاول مرة أخرى لاحقًا.")


def handle_message(msg):
    chat_id = msg["chat"]["id"]
    text = (msg.get("text") or "").strip().split("@")[0].lower()
    if text in ("/start", "/help"):
        if text == "/start":
            set_subscribed(chat_id, True)
        send_text(chat_id, WELCOME)
    elif text == "/stop":
        set_subscribed(chat_id, False)
        send_text(chat_id, "تم إيقاف الإرسال اليومي. أرسل /start لإعادة التفعيل.")
    elif text == "/today":
        threading.Thread(target=run_today, args=(chat_id,), daemon=True).start()


def poll():
    offset = None
    log.info("البوت يعمل... (Ctrl+C للإيقاف)")
    while True:
        try:
            params = {"timeout": 50, "allowed_updates": ["message"]}
            if offset is not None:
                params["offset"] = offset
            for update in tg("getUpdates", **params):
                offset = update["update_id"] + 1
                if "message" in update:
                    handle_message(update["message"])
        except KeyboardInterrupt:
            raise
        except Exception as e:
            log.error("خطأ في الاستقبال: %s", e)
            time.sleep(5)


def run_once():
    """وضع GitHub Actions: يبني تقرير اليوم ويرسله إلى CHAT_IDS ثم ينتهي."""
    chat_ids = [c.strip() for c in env("CHAT_IDS", "").split(",") if c.strip()]
    if not chat_ids:
        sys.exit("المتغير CHAT_IDS ناقص (رقم محادثتك في تيليجرام)")
    messages = build_daily(datetime.now(TZ).date())
    for chat_id in chat_ids:
        for msg in messages:
            send_text(chat_id, msg)
    log.info("تم الإرسال إلى %d محادثة", len(chat_ids))


def main():
    required = {
        "TELEGRAM_BOT_TOKEN": TELEGRAM_TOKEN,
        "FOOTBALL_DATA_API_KEY": FOOTBALL_KEY,
    }
    missing = [name for name, value in required.items() if not value]
    if not (GEMINI_KEY or ANTHROPIC_KEY):
        missing.append("GEMINI_API_KEY (أو ANTHROPIC_API_KEY)")
    if missing:
        sys.exit("المتغيرات الناقصة في ملف .env: " + ", ".join(missing))

    if "--once" in sys.argv:
        run_once()
        return

    threading.Thread(target=scheduler, daemon=True).start()
    try:
        poll()
    except KeyboardInterrupt:
        log.info("تم الإيقاف")


if __name__ == "__main__":
    main()
