import json, os, re, subprocess, sys, time, urllib.parse, urllib.request

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
OWNER = int(os.environ["TELEGRAM_CHAT_ID"])
DEADLINE = time.time() + int(os.environ.get("BOT_MAX_MINUTES", "340")) * 60
API = f"https://api.telegram.org/bot{TOKEN}"
WORKDIR = os.path.abspath("workspace")
os.makedirs(WORKDIR, exist_ok=True)
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def call(method, **params):
    data = urllib.parse.urlencode(params).encode()
    with urllib.request.urlopen(urllib.request.Request(f"{API}/{method}", data), timeout=60) as r:
        return json.load(r)


def send(text):
    text = text.strip() or "(لا يوجد رد)"
    for i in range(0, len(text), 4000):
        call("sendMessage", chat_id=OWNER, text=text[i:i + 4000])


def ask(prompt):
    try:
        p = subprocess.run(
            ["opencode", "run", "-m", "llamacpp/qwen", prompt],
            cwd=WORKDIR, capture_output=True, text=True, timeout=900,
        )
        out = ANSI.sub("", (p.stdout or "") + (p.stderr if p.returncode else ""))
        return out
    except subprocess.TimeoutExpired:
        return "انتهت المهلة (15 دقيقة) قبل اكتمال الرد."


def main():
    send("✅ البوت يعمل الآن. أرسل /stop لإيقافه.")
    offset = None
    while time.time() < DEADLINE:
        try:
            params = {"timeout": 30, "allowed_updates": json.dumps(["message"])}
            if offset:
                params["offset"] = offset
            updates = call("getUpdates", **params).get("result", [])
        except Exception as e:
            print("poll error:", e, file=sys.stderr)
            time.sleep(5)
            continue
        for u in updates:
            offset = u["update_id"] + 1
            msg = u.get("message") or {}
            # تجاهل أي شخص غير المالك
            if msg.get("chat", {}).get("id") != OWNER:
                continue
            text = (msg.get("text") or "").strip()
            if not text:
                continue
            if text == "/stop":
                send("⏹ تم الإيقاف.")
                return
            call("sendChatAction", chat_id=OWNER, action="typing")
            send(ask(text))
    send("⏳ انتهت الجلسة، سيعود البوت مع التشغيل التالي. الرسائل المرسلة الآن ستُعالَج عند عودته.")


if __name__ == "__main__":
    main()
