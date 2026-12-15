#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""串行慢速补抓深大(szu)静态详情页正文，写入 data/data.json 的 item["detail"]。"""
import json, os, sys, time, random, re

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(BASE, "scripts"))
import crawler  # noqa: E402

DATA = os.path.join(BASE, "data", "data.json")


def main():
    with open(DATA, "r", encoding="utf-8") as f:
        d = json.load(f)
    items = d["items"]
    targets = [it for it in items
               if it.get("source") == "szu"
               and "bidding.szu.edu.cn" in (it.get("url") or "")
               and not it.get("detail")]
    print(f"[backfill-szu] 待补 {len(targets)} 条", flush=True)
    ok = 0
    fail = 0
    for i, it in enumerate(targets, 1):
        url = it.get("url", "")
        try:
            text = crawler._szu_fetch_detail_text(url)
            if text and len(text.strip()) > 20:
                it["detail"] = {"content": text[:6000]}
                ok += 1
            else:
                fail += 1
        except Exception as exc:
            fail += 1
            print(f"  [{i}/{len(targets)}] {url.split('/')[-1]} ERR {exc}", flush=True)
        if i % 10 == 0 or i == len(targets):
            print(f"  [{i}/{len(targets)}] ok={ok} fail={fail}", flush=True)
        time.sleep(0.8 + random.random() * 0.9)
    with open(DATA, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)
    print(f"[backfill-szu] 完成 ok={ok} fail={fail}", flush=True)


if __name__ == "__main__":
    main()
