#!/usr/bin/env python3
"""
Automated integration test for lanchat.py (runs 3 real instances on ONE machine).

    python test_lanchat.py          (takes ~40 s, needs no network)

Each instance runs with --ui plain and stdin/stdout pipes, so the test can type
commands and read what a user would see. Broadcasts go to 127.255.255.255.
"""
import glob, hashlib, os, shutil, subprocess, sys, tempfile, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = tempfile.mkdtemp(prefix="lanchat_test_")
results = []


class Inst:
    def __init__(self, name, port, *extra):
        self.name, self.out = name, []
        self.p = subprocess.Popen(
            [sys.executable, "-u", os.path.join(HERE, "lanchat.py"), "--name", name,
             "--port", str(port), "--bcast", "127.255.255.255", "--ui", "plain",
             "--downloads", os.path.join(WORK, "dl_" + name), *extra],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", bufsize=1, cwd=WORK)
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        for line in self.p.stdout:
            self.out.append(line.rstrip("\n"))

    def say(self, text, wait=0.5):
        self.p.stdin.write(text + "\n")
        self.p.stdin.flush()
        time.sleep(wait)

    def mark(self):
        return len(self.out)

    def since(self, mark=0):
        return "\n".join(self.out[mark:])


def check(label, cond):
    results.append(cond)
    print(("PASS  " if cond else "FAIL  ") + label)


def main():
    quan = Inst("Quan", 5001)
    minh = Inst("Minh", 5002)
    huy = Inst("Huy", 5003)
    time.sleep(4)

    print("\n== 3.1 / 3.2 UDP discovery and status")
    check("Quan discovers Minh and Huy", "Minh is online" in quan.since() and "Huy is online" in quan.since())
    m = quan.mark(); minh.say("/status away", 0.8)
    check("status change reaches other peers", "Minh is now away" in quan.since(m))
    m = quan.mark(); quan.say("/list")
    check("/list shows name, address and status", "Minh" in quan.since(m) and "away" in quan.since(m))

    print("\n== 5.3 error handling for bad input")
    m = quan.mark()
    quan.say("/foo"); quan.say("hello"); quan.say("/chat nobody"); quan.say("/send a.txt")
    s = quan.since(m)
    check("unknown command -> short help", "Unknown command" in s)
    check("message without partner -> hint", "No chat partner" in s)
    check("unknown user -> error", "No online user" in s)

    print("\n== 3.3 TCP chat, unread counters, UTF-8")
    quan.say("/chat Minh", 0.8)
    check("TCP connection opened", "Connected to Minh" in quan.since())
    quan.say("Xin chào Minh, demo chưa? 😀 \x1b[31m")
    quan.say("two"); quan.say("three")
    check("non-partner message -> 'N unread' notification", "New message from Quan (3 unread)" in minh.since())
    huy.say("/chat Quan"); huy.say("hi from Huy")
    minh.say("/chat Quan", 0.8)
    s = minh.since()
    check("/chat shows the unread messages", "3 unread:" in s and "[Quan] three" in s)
    check("Vietnamese + emoji survive framing", "Xin chào Minh, demo chưa? 😀" in s)
    check("terminal escape codes are stripped", "\x1b" not in s)
    m = quan.mark(); minh.say("ok, which part?", 0.6)
    check("chat works in both directions", "[Minh] ok, which part?" in quan.since(m))

    print("\n== 3.4 file transfer")
    data = os.urandom(3 * 1024 * 1024 + 123)
    with open(os.path.join(WORK, "big.bin"), "wb") as f:
        f.write(data)
    m = quan.mark(); mm = minh.mark(); quan.say("/send big.bin", 1.5)
    check("receiver is ASKED first: 'File offer #1 from Quan'", "File offer #1 from Quan" in minh.since(mm))
    check("nothing is saved before /accept (no file, no .part)",
          glob.glob(os.path.join(WORK, "dl_Minh", "*")) == [])
    minh.say("/accept", 3)
    got = os.path.join(WORK, "dl_Minh", "big.bin")
    check("received file is byte-identical (SHA-256)",
          os.path.exists(got) and hashlib.sha256(open(got, "rb").read()).digest() == hashlib.sha256(data).digest())
    check("sender prints 100% Done", "100%  Done." in quan.since(m))
    m = quan.mark(); quan.say("/send missing.pdf")
    check("file not found -> error, no crash", "File not found" in quan.since(m))
    open(os.path.join(WORK, "my empty file.txt"), "w").close()
    quan.say('/send "my empty file.txt"', 1); minh.say("/accept", 1.2)
    check("empty file and spaces in name", os.path.exists(os.path.join(WORK, "dl_Minh", "my empty file.txt")))
    open(os.path.join(WORK, "dup.txt"), "w").write("x")
    quan.say("/send dup.txt", 1); minh.say("/accept", 1); quan.say("/send dup.txt", 1); minh.say("/accept", 1)
    check("name clash -> 'dup (1).txt' (no overwrite)", os.path.exists(os.path.join(WORK, "dl_Minh", "dup (1).txt")))

    print("\n== file offers: reject, risky type, no answer")
    before = sorted(os.listdir(os.path.join(WORK, "dl_Minh")))
    m = quan.mark(); mm = minh.mark(); quan.say("/send dup.txt", 1); minh.say("/reject", 1.2)
    check("/reject -> sender is told 'Rejected by Minh'", "Rejected by Minh" in quan.since(m))
    check("/reject -> nothing saved", sorted(os.listdir(os.path.join(WORK, "dl_Minh"))) == before)
    open(os.path.join(WORK, "setup.exe"), "wb").write(b"MZ")
    mm = minh.mark(); quan.say("/send setup.exe", 1.2)
    check(".exe offer shows a malware warning", "may contain malware" in minh.since(mm))
    minh.say("/reject", .5)
    minh.say("/accept", .5)
    check("/accept with nothing pending -> message", "No file offers are waiting" in minh.since(mm))
    late = Inst("Late", 5005, "--offer-timeout", "2")
    time.sleep(4)
    quan.say("/chat Late", 1); m = quan.mark(); quan.say("/send dup.txt", 3.5)
    check("no answer -> offer expires, sender told", "No answer" in quan.since(m) and "expired" in late.since())
    check("expired offer -> nothing saved", glob.glob(os.path.join(WORK, "dl_Late", "*")) == [])
    quan.say("/chat Minh", .8)

    print("\n== chat keeps working while a file is being sent")
    slow = Inst("Slow", 5004, "--file-delay", "0.1")
    time.sleep(4)
    slow.say("/chat Minh", 0.8)
    with open(os.path.join(WORK, "mid.bin"), "wb") as f:
        f.write(os.urandom(4 * 1024 * 1024))
    m = slow.mark(); slow.say("/send mid.bin", 1); minh.say("/accept", .5)
    minh.say("/chat Slow", 0.5)
    mm = minh.mark(); slow.say("typed during the transfer", 0.5)
    check("message arrives while transfer is still running",
          "typed during the transfer" in minh.since(mm) and "Done" not in slow.since(m))
    slow.p.kill(); time.sleep(1.5)                     # sender crashes mid-transfer
    check("interrupted transfer -> partial file deleted",
          glob.glob(os.path.join(WORK, "dl_Minh", "mid.bin*")) == [])
    check("receiver shows an error", "partial file deleted" in minh.since(mm))

    print("\n== /leave, crash, timeout, /quit")
    m = minh.mark(); quan.say("/leave", 0.6)
    check("/leave -> other side notified", "Quan left the chat" in minh.since(m))
    m = quan.mark(); quan.say("/chat Huy", 0.8); huy.p.kill(); time.sleep(1)
    quan.say("are you there?", 0.6)
    check("crashed peer detected -> notice, back to main prompt", "Connection with Huy lost" in quan.since(m))
    time.sleep(10.5)
    check("crashed peer removed after 10 s timeout", "Huy went offline" in quan.since(m))
    m = quan.mark(); quan.say("/chat Huy", 0.5)
    check("chat with offline user -> error, program alive", "No online user" in quan.since(m) and quan.p.poll() is None)
    m = quan.mark(); minh.say("/quit", 1)
    check("/quit -> others see 'offline' immediately (GOODBYE)", "Minh went offline" in quan.since(m) and "no heartbeat" not in quan.since(m))
    quan.say("/quit", 0.7)
    check("program exits cleanly", quan.p.poll() is not None)

    for p in (quan, minh, huy, slow, late):
        if p.p.poll() is None:
            p.p.kill()
    shutil.rmtree(WORK, ignore_errors=True)
    print(f"\n{sum(results)}/{len(results)} checks passed")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
