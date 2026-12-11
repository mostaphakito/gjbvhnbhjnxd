import json, os, re, subprocess, sys, threading, time, urllib.parse, urllib.request

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
OWNER = int(os.environ["TELEGRAM_CHAT_ID"])
DEADLINE = time.time() + int(os.environ.get("BOT_MAX_MINUTES", "340")) * 60
API = f"https://api.telegram.org/bot{TOKEN}"

ROOT = os.path.abspath(".")
WORKDIR = os.path.join(ROOT, "workspace")
MEMDIR = os.path.join(WORKDIR, "memory")
HIST = os.path.join(MEMDIR, "history.jsonl")   # السجل الكامل
NOTES = os.path.join(MEMDIR, "notes.md")       # ملاحظات ثابتة
os.makedirs(MEMDIR, exist_ok=True)

RECENT = 8          # عدد آخر الحوارات التي تُرسل مع كل طلب
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


# ---------- تلغرام ----------
def call(method, **params):
    data = urllib.parse.urlencode(params).encode()
    with urllib.request.urlopen(urllib.request.Request(f"{API}/{method}", data), timeout=60) as r:
        return json.load(r)


def send(text):
    text = text.strip() or "(لا يوجد رد)"
    for i in range(0, len(text), 4000):
        call("sendMessage", chat_id=OWNER, text=text[i:i + 4000])


# ---------- الذاكرة ----------
def load_history():
    items = []
    try:
        with open(HIST, encoding="utf-8") as f:
            for line in f:
                try:
                    items.append(json.loads(line))
                except ValueError:
                    pass
    except FileNotFoundError:
        pass
    return items


def read_notes():
    try:
        with open(NOTES, encoding="utf-8") as f:
            return f.read().strip()
    except FileNotFoundError:
        return ""


def sh(*args):
    return subprocess.run(args, cwd=ROOT, capture_output=True, text=True)


def git_sync():
    """حفظ الذاكرة في المستودع حتى تبقى بعد انتهاء الجلسة."""
    try:
        sh("git", "add", "workspace/memory")
        if sh("git", "diff", "--cached", "--quiet").returncode == 0:
            return
        sh("git", "commit", "-m", "memory update")
        if sh("git", "push").returncode != 0:
            sh("git", "pull", "--rebase", "--autostash")
            sh("git", "push")
    except Exception as e:
        print("git sync error:", e, file=sys.stderr)


def save_exchange(user, bot):
    entry = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "user": user, "bot": bot[:3000]}
    with open(HIST, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    git_sync()


def build_prompt(user_text):
    hist = load_history()[-RECENT:]
    notes = read_notes()[-2000:]
    parts = [
        "أنت مساعد شخصي عبر تلغرام. أجب بلغة المستخدم وبإيجاز.",
        "ذاكرتك محفوظة في ملفات داخل المجلد memory/ : "
        "history.jsonl (السجل الكامل للحوارات) و notes.md (ملاحظات ثابتة). "
        "إذا لم تجد في السياق أدناه ما تحتاجه عن الحوارات السابقة، "
        "اقرأ هذه الملفات قبل الإجابة. لا تعدّلها إلا إذا طُلب منك.",
    ]
    if notes:
        parts.append("ملاحظات ثابتة:\n" + notes)
    if hist:
        lines = [f"المستخدم: {h['user'][:700]}\nأنت: {h['bot'][:700]}" for h in hist]
        parts.append("آخر الحوارات:\n" + "\n---\n".join(lines))
    else:
        parts.append("لا توجد حوارات سابقة في السياق؛ تحقق من memory/history.jsonl.")
    parts.append("رسالة المستخدم الآن:\n" + user_text)
    return "\n\n".join(parts)


# ---------- دردشة سريعة مباشرة مع النموذج (بدون OpenCode) ----------
LLAMA_URL = "http://127.0.0.1:8080/v1/chat/completions"


def chat(user_text):
    notes = read_notes()[-2000:]
    system = ("أنت مساعد شخصي عبر تلغرام. أجب بلغة المستخدم وبإيجاز ووضوح."
              " إذا سُئلت عن حوار سابق فاعتمد على الحوارات المرفقة.")
    if notes:
        system += "\nملاحظات ثابتة عن المستخدم:\n" + notes
    messages = [{"role": "system", "content": system}]
    for h in load_history()[-RECENT:]:
        messages.append({"role": "user", "content": h["user"][:700]})
        messages.append({"role": "assistant", "content": h["bot"][:700]})
    messages.append({"role": "user", "content": user_text})
    body = json.dumps({
        "model": "qwen", "messages": messages, "max_tokens": 500, "temperature": 0.7,
        "chat_template_kwargs": {"enable_thinking": False},
    }).encode()
    t0 = time.time()
    try:
        req = urllib.request.Request(LLAMA_URL, body, {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=600) as r:
            out = json.load(r)["choices"][0]["message"]["content"]
        print(f"chat done in {time.time()-t0:.0f}s", flush=True)
        return re.sub(r"<think>.*?</think>", "", out, flags=re.S).strip()
    except Exception as e:
        print("chat error:", e, flush=True)
        return f"تعذّر الرد: {e}"


# ---------- OpenCode ----------
def ask(prompt):
    t0 = time.time()
    try:
        p = subprocess.run(
            ["opencode", "run", "-m", "llamacpp/qwen", prompt],
            cwd=WORKDIR, capture_output=True, text=True, timeout=900,
        )
        print(f"opencode rc={p.returncode} in {time.time()-t0:.0f}s", flush=True)
        if p.stderr:
            print("opencode stderr:", p.stderr[-1500:], flush=True)
        return ANSI.sub("", (p.stdout or "") + (p.stderr if p.returncode else ""))
    except subprocess.TimeoutExpired:
        print("opencode timeout", flush=True)
        return "انتهت المهلة (15 دقيقة) قبل اكتمال الرد."


# ---------- الأوامر ----------
def handle_command(text):
    """يرجع True إن كانت الرسالة أمراً تمت معالجته."""
    if text.startswith("/remember"):
        note = text[len("/remember"):].strip()
        if not note:
            send("اكتب الملاحظة بعد الأمر: /remember ...")
        else:
            with open(NOTES, "a", encoding="utf-8") as f:
                f.write(f"- {note}\n")
            git_sync()
            send("📝 تم حفظ الملاحظة.")
        return True
    if text == "/memory":
        n = len(load_history())
        notes = read_notes() or "(لا توجد ملاحظات)"
        send(f"عدد الحوارات المحفوظة: {n}\n\nالملاحظات:\n{notes}")
        return True
    if text == "/forget":
        open(HIST, "w").close()
        git_sync()
        send("🗑 تم مسح سجل الحوارات (الملاحظات الثابتة باقية).")
        return True
    return False


def main():
    send(f"✅ البوت يعمل الآن. الحوارات المحفوظة: {len(load_history())}\n"
         "رد سريع مباشر على أي رسالة. للمهام البرمجية: /agent مهمتك\n"
         "الأوامر: /remember /memory /forget /stop")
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
            if msg.get("chat", {}).get("id") != OWNER:
                continue
            text = (msg.get("text") or "").strip()
            if not text:
                continue
            if text == "/stop":
                send("⏹ تم الإيقاف.")
                return
            if handle_command(text):
                continue
            print("got message:", text[:80], flush=True)
            if text.startswith(("/agent", "/code")):
                task = text.split(None, 1)[1] if " " in text else ""
                if not task:
                    send("اكتب المهمة بعد الأمر: /agent ...")
                    continue
                send("🛠 وضع الوكيل (OpenCode)، قد يستغرق عدة دقائق...")
                reply = ask(build_prompt(task))
            else:
                call("sendChatAction", chat_id=OWNER, action="typing")
                task = text
                reply = chat(text)
            send(reply)
            save_exchange(task, reply)
    send("⏳ انتهت الجلسة، سيعود البوت مع التشغيل التالي. الرسائل المرسلة الآن ستُعالَج عند عودته.")


if __name__ == "__main__":
    main()
