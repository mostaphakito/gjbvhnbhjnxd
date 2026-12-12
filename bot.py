import base64, html, json, mimetypes, os, re, subprocess, sys, threading, time
import urllib.error, urllib.parse, urllib.request

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
OWNER = int(os.environ["TELEGRAM_CHAT_ID"])
DEADLINE = time.time() + int(os.environ.get("BOT_MAX_MINUTES", "340")) * 60
API = f"https://api.telegram.org/bot{TOKEN}"
FILE_API = f"https://api.telegram.org/file/bot{TOKEN}"

ROOT = os.path.abspath(".")
WORKDIR = os.path.join(ROOT, "workspace")
MEMDIR = os.path.join(WORKDIR, "memory")
INBOX = os.path.join(WORKDIR, "inbox")
HIST = os.path.join(MEMDIR, "history.jsonl")
NOTES = os.path.join(MEMDIR, "notes.md")
for d in (MEMDIR, INBOX):
    os.makedirs(d, exist_ok=True)

MAIN_URL = "http://127.0.0.1:8080/v1/chat/completions"
VISION_URL = "http://127.0.0.1:8081/v1/chat/completions"
RECENT = 8
AGENT_TIMEOUT = int(os.environ.get("AGENT_TIMEOUT_MIN", "20")) * 60
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

SHOW_THINK = True        # /think لتبديلها
LAST_FILE = None         # آخر ملف أُرسل (مسار نسبي، وقت)

STYLE = (
    "أنت مساعد شخصي عبر تلغرام. نظّم كل جواب بوضوح: ابدأ بالخلاصة في جملة واحدة، "
    "ثم التفاصيل في نقاط قصيرة أو عناوين صغيرة عند الحاجة، وضع أي كود داخل ```. "
    "أجب بلغة المستخدم بلا حشو ولا تحذيرات غير لازمة. إن لم تعرف فقل ذلك ولا تخترع."
)
THINK_FMT = (
    "\nاستخدم هذا الشكل دائماً:\n"
    "التفكير: ثلاث إلى خمس نقاط قصيرة (ماذا يطلب المستخدم؟ ما المعطيات؟ ما خطتك؟)\n"
    "الجواب: ثم الإجابة النهائية المنظمة."
)
AGENTS_MD = """# قواعد العمل
- قبل أي إجراء اكتب سطراً واحداً بخطتك.
- اقرأ الملف قبل تعديله، وعدّل أقل قدر ممكن.
- الملفات المرفقة من المستخدم في مجلد inbox/.
- ذاكرة المستخدم في memory/ (history.jsonl و notes.md)؛ لا تعدّلها إلا إذا طُلب منك.
- في النهاية اكتب ملخصاً بهذا الشكل: **ما تم** / **الملفات المتأثرة** / **ملاحظات**.
- أجب بلغة المستخدم.
"""
if not os.path.exists(os.path.join(WORKDIR, "AGENTS.md")):
    with open(os.path.join(WORKDIR, "AGENTS.md"), "w", encoding="utf-8") as f:
        f.write(AGENTS_MD)


# ================= تلغرام =================
def call(method, **params):
    data = urllib.parse.urlencode(params).encode()
    with urllib.request.urlopen(urllib.request.Request(f"{API}/{method}", data), timeout=60) as r:
        return json.load(r)


def md_to_html(text):
    def esc(s):
        return html.escape(s, quote=False)

    def fmt(s):
        s = esc(s)
        s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s)
        s = re.sub(r"^#{1,6}\s*(.+)$", r"<b>\1</b>", s, flags=re.M)
        s = re.sub(r"^\s*[-*]\s+", "• ", s, flags=re.M)
        return s

    out, pos = [], 0
    for m in re.finditer(r"```[^\n]*\n(.*?)```|`([^`\n]+)`", text, flags=re.S):
        out.append(fmt(text[pos:m.start()]))
        if m.group(1) is not None:
            out.append("<pre>" + esc(m.group(1)) + "</pre>")
        else:
            out.append("<code>" + esc(m.group(2)) + "</code>")
        pos = m.end()
    out.append(fmt(text[pos:]))
    return "".join(out)


def split_text(text, limit=3500):
    chunks, cur = [], ""
    for para in text.split("\n\n"):
        while len(para) > limit:
            if cur:
                chunks.append(cur); cur = ""
            chunks.append(para[:limit]); para = para[limit:]
        if len(cur) + len(para) + 2 > limit and cur:
            chunks.append(cur); cur = para
        else:
            cur = f"{cur}\n\n{para}" if cur else para
    if cur:
        chunks.append(cur)
    return chunks or [""]


def send(text, fmt=True):
    text = text.strip() or "(لا يوجد رد)"
    for chunk in split_text(text):
        if fmt:
            try:
                call("sendMessage", chat_id=OWNER, text=md_to_html(chunk), parse_mode="HTML")
                continue
            except Exception:
                pass
        call("sendMessage", chat_id=OWNER, text=chunk)


def send_file(path, caption=""):
    subprocess.run(
        ["curl", "-s", "-S", "-F", f"chat_id={OWNER}", "-F", f"caption={caption[:200]}",
         "-F", f"document=@{path}", f"{API}/sendDocument"],
        capture_output=True, timeout=180,
    )


def download(file_id, name):
    info = call("getFile", file_id=file_id)["result"]
    safe = re.sub(r"[^\w.\-]", "_", name)
    dest = os.path.join(INBOX, safe)
    urllib.request.urlretrieve(f"{FILE_API}/{info['file_path']}", dest)
    return dest


class Progress:
    """رسالة واحدة تتحدث أثناء عمل الوكيل لتُظهر ماذا يفعل."""
    def __init__(self, title):
        self.title, self.lines, self.last = title, [], 0.0
        self.mid = call("sendMessage", chat_id=OWNER, text=title)["result"]["message_id"]

    def add(self, line):
        self.lines.append(line[:160])
        if time.time() - self.last >= 2:
            self.flush()

    def flush(self):
        text = self.title + "\n" + "\n".join(self.lines[-15:])
        try:
            call("editMessageText", chat_id=OWNER, message_id=self.mid, text=text[:4000])
        except Exception:
            pass
        self.last = time.time()


# ================= الذاكرة =================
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
    try:
        sh("git", "add", "workspace/memory")
        if sh("git", "diff", "--cached", "--quiet").returncode == 0:
            return
        c = sh("git", "commit", "-m", "memory update")
        print("git commit:", c.returncode, (c.stdout + c.stderr)[-200:], flush=True)
        r = sh("git", "push")
        if r.returncode != 0:
            print("git push فشل، أعيد المحاولة:", r.stderr[-400:], flush=True)
            sh("git", "pull", "--rebase", "--autostash")
            r = sh("git", "push")
        print("git push:", r.returncode, r.stderr[-200:], flush=True)
    except Exception as e:
        print("git sync error:", e, flush=True)


def save_exchange(user, bot):
    entry = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "user": user[:1500], "bot": bot[:3000]}
    with open(HIST, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    git_sync()


# ================= النموذج الرئيسي (دردشة مع عرض التفكير) =================
def build_messages(user_text):
    notes = read_notes()[-2000:]
    system = STYLE + (THINK_FMT if SHOW_THINK else "")
    if notes:
        system += "\nملاحظات ثابتة عن المستخدم:\n" + notes
    msgs = [{"role": "system", "content": system}]
    for h in load_history()[-RECENT:]:
        msgs.append({"role": "user", "content": h["user"][:700]})
        msgs.append({"role": "assistant", "content": h["bot"][:700]})
    msgs.append({"role": "user", "content": user_text})
    return msgs


def split_think(buf):
    if "الجواب:" in buf:
        t, a = buf.split("الجواب:", 1)
        return t.replace("التفكير:", "", 1).strip(), a.strip()
    return "", buf.strip()


def chat(user_text):
    """يبث الرد من النموذج؛ يرسل التفكير فور اكتماله ثم يرجع الجواب النهائي."""
    body = json.dumps({
        "model": "qwen", "messages": build_messages(user_text),
        "max_tokens": 900, "temperature": 0.6, "stream": True,
    }).encode()
    buf, think_sent, t0 = "", False, time.time()
    try:
        req = urllib.request.Request(MAIN_URL, body, {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=900) as r:
            for raw in r:
                line = raw.decode("utf-8", "ignore").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    buf += json.loads(data)["choices"][0]["delta"].get("content") or ""
                except (ValueError, KeyError, IndexError):
                    continue
                if SHOW_THINK and not think_sent and "الجواب:" in buf:
                    thinking, _ = split_think(buf)
                    if thinking:
                        send("💭 التفكير:\n" + thinking)
                    think_sent = True
    except Exception as e:
        print("chat error:", e, flush=True)
        return f"تعذّر الرد: {e}"
    print(f"chat done in {time.time()-t0:.0f}s", flush=True)
    thinking, answer = split_think(buf)
    if not think_sent and SHOW_THINK and thinking:
        send("💭 التفكير:\n" + thinking)
    return answer or "(لا يوجد رد)"


# ================= الرؤية =================
def vision_describe(path, caption=""):
    q = ("صف هذه الصورة بدقة: العناصر الرئيسية، التخطيط، الألوان، وانسخ أي نص ظاهر حرفياً. "
         "إن كانت لقطة شاشة أو كوداً أو رسالة خطأ فانسخ محتواها كاملاً.")
    if caption:
        q += f"\nركّز على ما يطلبه المستخدم: {caption}"
    b64 = base64.b64encode(open(path, "rb").read()).decode()
    mime = mimetypes.guess_type(path)[0] or "image/jpeg"
    body = json.dumps({
        "model": "vision", "max_tokens": 700, "temperature": 0.2,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": q},
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
        ]}],
    }).encode()
    try:
        req = urllib.request.Request(VISION_URL, body, {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=900) as r:
            return json.load(r)["choices"][0]["message"]["content"].strip()
    except Exception as e:
        print("vision error:", e, flush=True)
        return f"(تعذّر تحليل الصورة: {e})"


# ================= الوكيل (OpenCode) =================
ICONS = {"read": "📖", "write": "📝", "edit": "✏️", "bash": "💻",
         "glob": "🔍", "grep": "🔍", "list": "📂", "webfetch": "🌐"}


def rel(p):
    return os.path.relpath(p, WORKDIR)


def snapshot():
    snap = {}
    for dp, dn, fn in os.walk(WORKDIR):
        dn[:] = [d for d in dn if d not in {".git", "node_modules", "memory", ".opencode"}]
        for f in fn:
            p = os.path.join(dp, f)
            try:
                snap[p] = os.stat(p).st_mtime_ns
            except OSError:
                pass
    return snap


def agent_prompt(task):
    parts = ["ذاكرتك في memory/ (history.jsonl و notes.md)؛ اقرأها إذا احتجت سياقاً سابقاً."]
    notes = read_notes()[-1500:]
    if notes:
        parts.append("ملاحظات ثابتة:\n" + notes)
    hist = load_history()[-4:]
    if hist:
        parts.append("آخر الحوارات:\n" + "\n---\n".join(
            f"المستخدم: {h['user'][:400]}\nأنت: {h['bot'][:400]}" for h in hist))
    if LAST_FILE and time.time() - LAST_FILE[1] < 1800 and LAST_FILE[0] not in task:
        parts.append(f"آخر ملف أرسله المستخدم: {LAST_FILE[0]}")
    parts.append("المهمة:\n" + task)
    return "\n\n".join(parts)


def run_agent(task):
    before = snapshot()
    prog = Progress("🛠 الوكيل يعمل...")
    proc = subprocess.Popen(
        ["opencode", "run", "--format", "json", "-m", "llamacpp/qwen", agent_prompt(task)],
        cwd=WORKDIR, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    timed_out = []
    timer = threading.Timer(AGENT_TIMEOUT, lambda: (timed_out.append(1), proc.kill()))
    timer.start()
    pending, raw, got_events = [], [], False
    for line in proc.stdout:
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            raw.append(ANSI.sub("", line))
            continue
        got_events = True
        t, part = ev.get("type"), ev.get("part") or {}
        if t == "text":
            pending.append(part.get("text", ""))
        elif t == "tool_use":
            if pending:
                prog.add("💭 " + " ".join(pending).strip()[:150])
                pending = []
            st = part.get("state") or {}
            inp = st.get("input") or {}
            arg = (inp.get("filePath") or inp.get("path") or inp.get("command")
                   or inp.get("pattern") or json.dumps(inp, ensure_ascii=False))
            arg = str(arg).replace(WORKDIR + "/", "")
            tool = part.get("tool", "?")
            prog.add(f"{ICONS.get(tool, '🔧')} {tool}: {arg}")
            if st.get("status") == "error":
                prog.add("⚠️ فشلت الخطوة: " + str(st.get("output", ""))[:100])
    proc.wait()
    timer.cancel()
    prog.add("✅ انتهى" if not timed_out else "⏱ أوقفته المهلة")
    prog.flush()
    final = "\n".join(pending).strip()
    if not final and not got_events:
        final = "\n".join(raw)[-3000:]
    if timed_out:
        final += f"\n\n⏱ توقف الوكيل بسبب المهلة ({AGENT_TIMEOUT // 60} دقيقة)."
    after = snapshot()
    changed = [p for p, m in after.items() if before.get(p) != m][:5]
    return final.strip() or "(انتهى التنفيذ دون رد نصي)", changed


def agent_and_reply(task):
    reply, changed = run_agent(task)
    send(reply)
    for p in changed:
        try:
            if os.path.getsize(p) < 45 * 1024 * 1024:
                send_file(p, "📎 " + rel(p))
        except OSError:
            pass
    save_exchange(task, reply + (f"\n[ملفات: {', '.join(rel(p) for p in changed)}]" if changed else ""))


# ================= معالجة الرسائل =================
def handle_image(path, caption):
    global LAST_FILE
    LAST_FILE = (rel(path), time.time())
    send("👁 أحلل الصورة...", fmt=False)
    desc = vision_describe(path, caption)
    send("👁 ما رأيته في الصورة:\n" + desc[:1800])
    if caption.startswith(("/agent", "/code")):
        task = caption.split(None, 1)[1] if " " in caption else "تعامل مع الصورة المرفقة"
        agent_and_reply(f"{task}\n\n[صورة مرفقة: {rel(path)}]\n[وصفها من نموذج الرؤية]: {desc}")
    elif caption:
        call("sendChatAction", chat_id=OWNER, action="typing")
        reply = chat(f"[وصف الصورة من نموذج الرؤية]\n{desc}\n\n[طلب المستخدم]\n{caption}")
        send(reply)
        save_exchange(f"[صورة] {caption}", reply)
    else:
        save_exchange("[صورة]", desc)


def handle_file(path, caption):
    global LAST_FILE
    LAST_FILE = (rel(path), time.time())
    if not caption:
        send(f"📎 حُفظ الملف في {rel(path)}.\nأرسل مهمتك الآن (مثل: /agent عدّل كذا) وسأعمل عليه.", fmt=False)
        return
    task = caption.split(None, 1)[1] if caption.startswith(("/agent", "/code")) and " " in caption else caption
    agent_and_reply(f"{task}\n\n[ملف مرفق: {rel(path)}]")


def handle_command(text):
    global SHOW_THINK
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
        send(f"عدد الحوارات المحفوظة: {len(load_history())}\n\nالملاحظات:\n{read_notes() or '(لا توجد)'}")
        return True
    if text == "/forget":
        open(HIST, "w").close()
        git_sync()
        send("🗑 تم مسح سجل الحوارات (الملاحظات الثابتة باقية).")
        return True
    if text == "/think":
        SHOW_THINK = not SHOW_THINK
        send("💭 عرض التفكير: " + ("مفعّل" if SHOW_THINK else "متوقف"))
        return True
    if text in ("/help", "/start"):
        send(HELP)
        return True
    return False


HELP = (
    "**الاستخدام**\n"
    "• رسالة عادية: رد مباشر مع عرض التفكير.\n"
    "• /agent مهمتك: الوكيل ينفذ على الملفات ويعرض خطواته.\n"
    "• صورة (+تعليق): أحللها ثم أجيب حسب تعليقك. تعليق يبدأ بـ /agent يجعل الوكيل يعالجها.\n"
    "• ملف + تعليق: الوكيل يعدّله ويرسل لك النسخة المعدلة.\n"
    "**الأوامر**: /think /remember /memory /forget /stop /help"
)


def handle_message(msg):
    text = (msg.get("text") or msg.get("caption") or "").strip()
    if msg.get("photo"):
        path = download(msg["photo"][-1]["file_id"], f"photo_{int(time.time())}.jpg")
        return handle_image(path, text)
    doc = msg.get("document")
    if doc:
        path = download(doc["file_id"], doc.get("file_name") or f"file_{int(time.time())}")
        if (doc.get("mime_type") or "").startswith("image/"):
            return handle_image(path, text)
        return handle_file(path, text)
    if not text:
        return
    if handle_command(text):
        return
    if text.startswith(("/agent", "/code")):
        task = text.split(None, 1)[1] if " " in text else ""
        if not task:
            return send("اكتب المهمة بعد الأمر: /agent ...")
        return agent_and_reply(task)
    call("sendChatAction", chat_id=OWNER, action="typing")
    reply = chat(text)
    send(reply)
    save_exchange(text, reply)


def main():
    send(f"✅ البوت يعمل. الحوارات المحفوظة: {len(load_history())}\n"
         "اكتب /help لعرض طريقة الاستخدام.", fmt=False)
    offset = None
    while time.time() < DEADLINE:
        try:
            params = {"timeout": 30, "allowed_updates": json.dumps(["message"])}
            if offset:
                params["offset"] = offset
            updates = call("getUpdates", **params).get("result", [])
        except Exception as e:
            print("poll error:", e, file=sys.stderr, flush=True)
            time.sleep(5)
            continue
        for u in updates:
            offset = u["update_id"] + 1
            msg = u.get("message") or {}
            if msg.get("chat", {}).get("id") != OWNER:
                continue
            if (msg.get("text") or "").strip() == "/stop":
                send("⏹ تم الإيقاف.", fmt=False)
                return
            try:
                handle_message(msg)
            except Exception as e:
                print("handler error:", repr(e), flush=True)
                try:
                    send(f"⚠️ حدث خطأ: {e}", fmt=False)
                except Exception:
                    pass
    send("⏳ انتهت الجلسة، سيعود البوت مع التشغيل التالي. الرسائل المرسلة الآن ستُعالَج عند عودته.", fmt=False)


if __name__ == "__main__":
    main()
