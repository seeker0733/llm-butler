#!/bin/zsh
# qwen4-mem.sh — 内存 / swap 速览（macOS，只读，不改任何设置）
# 用法：
#   qwen4-mem.sh        输出一次
#   qwen4-mem.sh -w     每 2 秒刷新（Ctrl+C 退出）
# 环境变量（可选）：QWEN4_PORT（默认 8080）、QWEN4_CACHE_DIR（默认 ~/tools/qwen4-cache）
set -u

render() {
python3 - <<'PY'
import subprocess, re, os, shutil

def sh(cmd):
    try:
        return subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=8).stdout
    except Exception:
        return ""

GB = 1024**3

# ---- 物理内存 ----
total = int(sh("sysctl -n hw.memsize").strip() or 0)
vs = sh("vm_stat")
m = re.search(r'page size of (\d+) bytes', vs)
ps = int(m.group(1)) if m else 16384
def pages(name):
    mm = re.search(rf'{re.escape(name)}:\s+(\d+)', vs)
    return int(mm.group(1)) if mm else 0

free = pages('Pages free'); spec = pages('Pages speculative')
active = pages('Pages active'); inactive = pages('Pages inactive')
wired = pages('Pages wired down'); purge = pages('Pages purgeable')
filebacked = pages('File-backed pages'); anon = pages('Anonymous pages')
comp = pages('Pages occupied by compressor'); stored = pages('Pages stored in compressor')
swapin = pages('Swapins'); swapout = pages('Swapouts')

def g(n): return n * ps / GB

# 活动监视器口径近似：已用 = App(匿名-可清除) + 联动 + 压缩；缓存文件 = file-backed + purgeable
app_mem = g(anon - purge if anon > purge else 0)
cached = g(filebacked + purge)
used = app_mem + g(wired) + g(comp)
freeish = g(free + spec)

print("=== 内存概览 ===")
print(f"物理内存 : {total/GB:.2f} GB")
print(f"已用(近似): {used:.2f} GB   [App {app_mem:.2f} + 联动(wired) {g(wired):.2f} + 压缩 {g(comp):.2f}]")
print(f"缓存/可清除: {cached:.2f} GB   空闲+投机: {freeish:.2f} GB")
print(f"压缩器    : 压缩前 {g(stored):.2f} GB -> 压缩后占 {g(comp):.2f} GB")
mp = sh("memory_pressure 2>/dev/null").strip().splitlines()
print("内存压力  :", mp[-1] if mp else "(memory_pressure 无输出)")

print()
print("=== Swap ===")
su = sh("sysctl vm.swapusage").strip()
print(su if su else "(读不到 vm.swapusage)")
print(f"累计换出  : {swapout:,} 页 = {g(swapout):.1f} GB（开机以来写入 swap 的量）")
print(f"累计换入  : {swapin:,} 页 = {g(swapin):.1f} GB")

print()
print("=== 内存占用前 10 进程（活动监视器口径：不含 GPU 联动内存）===")
top = sh("top -l 1 -o mem -n 10 -stats pid,command,mem,cpu 2>/dev/null")
if top.strip():
    lines = [l for l in top.splitlines() if l.strip()]
    # 取最后 10 行左右的数据行
    for l in lines[-11:]:
        print(" ", l.strip())
else:
    print("  (top 在当前环境不可用；你在自己的终端里运行本脚本会正常显示)")

print()
print("=== Qwen4 相关 ===")
pid = sh("pgrep -x llama-server | head -1").strip()
if pid:
    port = os.environ.get("QWEN4_PORT") or "8080"
    props = sh(f"curl -s -m 2 http://127.0.0.1:{port}/props")
    nctx = re.search(r'"n_ctx"\s*:\s*(\d+)', props)
    print(f"llama-server : 运行中 PID {pid} | n_ctx {nctx.group(1) if nctx else '?'}")
else:
    print("llama-server : 未运行")
cache = os.environ.get("QWEN4_CACHE_DIR") or os.path.expanduser("~/tools/qwen4-cache")
if os.path.isdir(cache):
    sz = 0
    for root, _, files in os.walk(cache):
        for f in files:
            try: sz += os.path.getsize(os.path.join(root, f))
            except OSError: pass
    print(f"磁盘 prompt 缓存: {sz/GB:.2f} GB  ({cache})")

print()
print("说明：活动监视器进程列的“内存”不含 Metal/GPU 联动内存；llama-server 的 ~20.5GB 权重和 KV 都记在")
print("      “联动内存”里（全系统约 22GB），所以进程列加起来远不到 30GB，这是正常现象。")
PY
}

WATCH=0
for a in "$@"; do
  case "$a" in
    -w|--watch) WATCH=1 ;;
    -h|--help) echo "用法: $0 [-w]"; exit 0 ;;
  esac
done

if [ "$WATCH" = 1 ]; then
  while true; do
    clear 2>/dev/null || true
    echo "内存 / swap 实时统计  $(date +%H:%M:%S)  （每 2 秒刷新，Ctrl+C 退出）"
    echo
    render
    sleep 2
  done
else
  render
fi
