#!/bin/zsh
# qwen4-stat.sh — 查看本地 Qwen4（llama-server）最近请求的速度 / token 统计
# 数据来源：llama-server 日志（llama-server 每次请求都会打印 timings）
# 用法：
#   qwen4-stat.sh          显示最近一次完成的请求 + 当前是否在跑
#   qwen4-stat.sh -w       每 2 秒刷新（看实时生成速度）
# 环境变量（可选）：QWEN4_LOG（默认 ~/tools/qwen4.log）
set -u

LOG="${QWEN4_LOG:-$HOME/tools/qwen4.log}"
WATCH=0
for a in "$@"; do
  case "$a" in
    -w|--watch) WATCH=1 ;;
    -h|--help) echo "用法: $0 [-w]"; exit 0 ;;
  esac
done

render() {
python3 - "$LOG" <<'PY'
import re, sys, os

log = sys.argv[1]
if not os.path.exists(log):
    print("找不到日志：", log); sys.exit(0)
lines = open(log, errors='replace').read().splitlines()

tasks = {}
order = []
err500 = 0

def T(tid):
    if tid not in tasks:
        tasks[tid] = {'id': tid, 'status': 'running'}
        order.append(tid)
    return tasks[tid]

for ln in lines:
    if 'got exception' in ln:
        err500 += 1
    m = re.search(r'task (\d+) \| (.*)', ln)
    if m:
        t = T(m.group(1)); msg = m.group(2)
        mm = re.search(r'prompt processing, n_tokens =\s*(\d+), progress = ([\d.]+), t = ([\d.]+) s / ([\d.]+) tokens per second', msg)
        if mm:
            t['pp_n'] = int(mm.group(1)); t['pp_progress'] = float(mm.group(2))
            t['pp_t'] = float(mm.group(3)); t['pp_tps'] = float(mm.group(4))
        if 'prompt eval time' in msg:
            mm = re.search(r'=\s*([\d.]+) ms\s*/\s*(\d+) tokens .*?([\d.]+) tokens per second', msg)
            if mm:
                t['prompt_ms'] = float(mm.group(1)); t['prompt_n'] = int(mm.group(2)); t['prefill_tps'] = float(mm.group(3))
        elif 'eval time' in msg:
            mm = re.search(r'=\s*([\d.]+) ms\s*/\s*(\d+) tokens .*?([\d.]+) tokens per second', msg)
            if mm:
                t['gen_ms'] = float(mm.group(1)); t['gen_n'] = int(mm.group(2)); t['decode_tps'] = float(mm.group(3))
        if 'total time' in msg:
            mm = re.search(r'=\s*([\d.]+) ms\s*/\s*(\d+) tokens', msg)
            if mm:
                t['total_ms'] = float(mm.group(1)); t['total_tokens'] = int(mm.group(2))
        if 'n_gen =' in msg:
            mm = re.search(r'n_gen =\s*(\d+), tg =\s*([\d.]+) t/s', msg)
            if mm:
                t['live_gen'] = int(mm.group(1)); t['live_tps'] = float(mm.group(2))
    m = re.search(r'stop: cancel task, id_task = (\d+)', ln)
    if m and m.group(1) in tasks:
        tasks[m.group(1)]['status'] = 'cancelled'
    m = re.search(r'release: id\s+\d+ \| task (\d+) \| stop processing: n_tokens = (\d+)', ln)
    if m and m.group(1) in tasks:
        t = tasks[m.group(1)]
        t['ctx_tokens'] = int(m.group(2))
        if t['status'] == 'running':
            t['status'] = 'done'

def fmt(n):
    return f"{n:,}" if isinstance(n, int) else str(n)

if not order:
    print("还没有请求记录")
else:
    last = tasks[order[-1]]
    running = last['status'] == 'running'
    if running:
        print(f"当前请求（task {last['id']}，进行中）")
        if 'prompt_n' in last:
            if 'gen_n' in last or 'live_gen' in last:
                print(f"  prefill : {fmt(last['prompt_n'])} tokens | {last.get('prefill_tps', 0):.1f} tok/s | {last.get('prompt_ms', 0)/1000:.1f} s")
                n = last.get('live_gen', last.get('gen_n', 0))
                tps = last.get('live_tps', last.get('decode_tps', 0))
                print(f"  已生成  : {fmt(n)} tokens | 当前 {tps:.1f} tok/s")
            else:
                print(f"  prefill : {fmt(last['prompt_n'])} tokens | {last.get('prefill_tps', 0):.1f} tok/s | {last.get('prompt_ms', 0)/1000:.1f} s（等待生成）")
        elif 'pp_progress' in last:
            print(f"  prefill 中: 已处理 {fmt(last.get('pp_n', 0))} tokens（进度 {last['pp_progress']*100:.0f}%）| {last.get('pp_tps', 0):.1f} tok/s | 已用 {last.get('pp_t', 0):.1f} s")
        else:
            print("  已启动，等待服务端输出首段进度（通常几秒内出现，可稍后再看）")
    else:
        status = {'done': '已完成', 'cancelled': '被取消'}.get(last['status'], last['status'])
        print(f"最近一次请求（task {last['id']}，{status}）")
        if 'prompt_n' in last:
            print(f"  prompt  : {fmt(last['prompt_n'])} tokens | prefill {last.get('prefill_tps', 0):.1f} tok/s | {last.get('prompt_ms', 0)/1000:.1f} s")
        if 'gen_n' in last:
            print(f"  output  : {fmt(last['gen_n'])} tokens | decode  {last.get('decode_tps', 0):.1f} tok/s | {last.get('gen_ms', 0)/1000:.1f} s")
        if 'total_ms' in last:
            print(f"  合计    : {last['total_ms']/1000:.1f} s | 共处理 {fmt(last.get('total_tokens', 0))} tokens")
        elif 'live_gen' in last:
            print(f"  已生成  : {fmt(last['live_gen'])} tokens | {last.get('live_tps', 0):.1f} tok/s")

    # 最近 5 次完成的请求汇总
    done = [tasks[i] for i in order if tasks[i]['status'] in ('done', 'cancelled') and 'gen_n' in tasks[i]][-5:]
    if done:
        print("最近完成的请求：")
        for t in done:
            st = '取消' if t['status'] == 'cancelled' else '完成'
            print(f"  task {t['id']:>6} | in {fmt(t.get('prompt_n', 0)):>7} | out {fmt(t.get('gen_n', 0)):>6} | "
                  f"prefill {t.get('prefill_tps', 0):5.1f} | decode {t.get('decode_tps', 0):5.1f} tok/s | {t.get('total_ms', 0)/1000:6.1f} s | {st}")

# 本进程累计（自本次启动）
completed = [tasks[i] for i in order
             if tasks[i]['status'] in ('done', 'cancelled')
             and ('prompt_n' in tasks[i] or 'gen_n' in tasks[i])]
tot_in = sum(t.get('prompt_n', 0) for t in completed)
tot_out = sum(t.get('gen_n', 0) for t in completed)
tot_pp_ms = sum(t.get('prompt_ms', 0) for t in completed)
tot_gen_ms = sum(t.get('gen_ms', 0) for t in completed)
print(f"本进程累计（自本次启动）：{len(completed)} 次请求 | 输入 {fmt(tot_in)} tokens | 输出 {fmt(tot_out)} tokens | 合计 {fmt(tot_in + tot_out)} tokens")
if tot_pp_ms or tot_gen_ms:
    print(f"  累计耗时：prefill {tot_pp_ms/1000:.1f} s | decode {tot_gen_ms/1000:.1f} s")

print(f"本进程 500 错误累计：{err500} 次")
PY
}

if [ "$WATCH" = 1 ]; then
  while true; do
    clear 2>/dev/null || true
    echo "Qwen4 实时统计（每 2 秒刷新，Ctrl+C 退出）  $(date +%H:%M:%S)"
    echo
    render
    sleep 2
  done
else
  render
fi
