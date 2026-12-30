#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
招投标信息抓取程序（多源版 v2）
- 抓取多个公开招标信息来源，统一过滤（4省 + 业务关键词 + 阶段多选 + 日期范围）
- 支持用户自定义源（sources_config.json）：CSS 选择器 / 正则 / JSON-API / Cookie 登录 / 分页
- 支持关键词及"类关键词"（同义词组）管理、日期范围（近1周/1月/3月/6月/1年/自定义）
- 输出 data/data.json 与 index.html（数据内嵌，纯静态前端筛选）

已接入源：
  1. ccgp   中国政府采购网·地方公告（政府源）7 栏目
  2. csg    南方电网供应链统一服务平台（央企源）6 栏目
  3. szggzy 深圳公共资源交易中心（政府源·JSON API：政府采购/建设工程/土地矿业/产权/拍卖/集体要素/医用耗材）

用法: python3 crawler.py [--days N] [--out-dir 目录]
"""
import argparse
import base64
import concurrent.futures
import hashlib
import json
import os
import random
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
import warnings
from datetime import datetime, timedelta
from urllib.parse import urljoin, urlparse

import requests

# ============ 全局限速与并发保护 ============
# 单域名限速：同一站点两次请求之间强制随机延时（默认 1200-2200ms），模拟人类浏览，防 WAF 封禁
_DOMAIN_LAST = {}        # domain -> 上次请求完成时间
_RLOCK = threading.Lock()
_LOG_LOCK = threading.Lock()
_SELECTOR_LOCK = threading.Lock()   # 探测回填写本地配置锁


def _log(*args):
    """线程安全日志打印。"""
    with _LOG_LOCK:
        print(*args, flush=True)


def domain_delay(url: str, min_gap: float = 1.2, max_gap: float = 2.2):
    """请求前调用：保证同一域名两次请求间隔 >= 随机 [min_gap, max_gap] 秒。
    乙方宝搜索页经实测能承受快速请求（10 连发 0.45s 间隔全部 200），单独提速；
    深圳地铁响应极快（0.3s）但首连慢，会话复用后按 0.3-0.6s 限速。"""
    if not url:
        return
    if "yfbzb.com" in url:
        min_gap, max_gap = 0.4, 0.7
    elif "shenzhenmc.com" in url:
        min_gap, max_gap = 0.3, 0.6
    try:
        host = urlparse(url).netloc or ""
    except Exception:  # noqa: BLE001
        return
    if not host:
        return
    with _RLOCK:
        now = time.time()
        last = _DOMAIN_LAST.get(host, 0.0)
        gap = random.uniform(min_gap, max_gap)
        wait = gap - (now - last)
        _DOMAIN_LAST[host] = now + max(0.0, wait)
    if wait > 0:
        time.sleep(wait)

# 全局 socket 超时：防止 DNS/TCP/TLS 建立阶段挂起（南网等站点会拖住连接直到默认超时）
socket.setdefaulttimeout(8)
warnings.filterwarnings("ignore", category=requests.packages.urllib3.exceptions.InsecureRequestWarning)
from bs4 import BeautifulSoup

# ============ 内置源配置 ============
SOURCES = [
    {
        "key": "ccgp",
        "name": "中国政府采购网",
        "kind": "政府",
        "base": "http://www.ccgp.gov.cn/cggg/dfgg/",
        "filter": False,   # 全量收录：不因未命中关键词而漏掉仍在进行（未截标）的项目；搜索/热词仍保留
        "days": 30,        # 覆盖全局窗口：招标公告投标期通常20-30天，仅7天会漏掉仍在投标期的在途项目
        "page_depth": 3,
        "columns": [
            ("gkzb", "招标公告"),
            ("jzxcs", "竞争性磋商"),
            ("jzxtpgg", "竞争性谈判"),
            ("zbgg", "中标公告"),
            ("cjgg", "成交公告"),
            ("gzgg", "更正公告"),
            ("qtgg", "其他公告"),
        ],
    },
    {
        "key": "csg",
        "name": "南方电网供应链统一服务平台",
        "kind": "央企",
        "base": "https://www.bidding.csg.cn/",
        "filter": False,   # 全量收录（同 ccgp）
        "page_depth": 1,
        "use_requests": True,
        "retries": 1,
        "columns": [
            ("zbgg", "招标公告"),
            ("zbcg", "采购公告"),
            ("fzbgg", "非招标公告"),
            ("zbhxrgs", "公示公告"),
            ("xygg", "寻源公告"),
            ("lxcggg", "零星采购公告"),
        ],
    },
]

# 深圳公共资源交易中心：JSON API 源（公告类型字段 jygg_gglxmc_rank1 不可靠，阶段由标题判断）
SZGGZY = {
    "key": "szggzy",
    "name": "深圳公共资源交易中心",
    "kind": "政府",
    "type": "api",
    "api_url": "https://www.szggzy.com/cms/api/v1/trade/content/page",
    "channels": [2850, 2851, 2852, 2853, 2854, 2855, 2856],
    "channel_names": {2850: "政府采购", 2851: "建设工程", 2852: "土地矿业", 2853: "产权交易",
                      2854: "拍卖交易", 2855: "集体企业要素", 2856: "医用耗材"},
}

# ============ 默认全局设置（可被 sources_config.json 的 settings 覆盖） ============
DEFAULT_SETTINGS = {
    "date_range_days": 7,      # 默认收集近 7 天；可选 7/30/90/180/365/自定义
    "stages": [],              # 空 = 全部阶段；多选如 ["规划","招标","中标"]
    "auto_detect": True,       # 选择器为空时允许自动探测（纯规则，0 积分）；False = 直接跳过
}

# 阶段判断规则（按优先级：更正 > 中标/成交 > 规划 > 招标）
STAGE_RULES = [
    ("更正", ["更正", "澄清", "答疑", "延期", "终止", "废标", "流标", "暂停", "变更"]),
    ("中标", ["中标", "成交", "结果公告", "定标", "中选", "候选人", "评标公示", "中签", "成交结果"]),
    ("规划", ["规划", "可研", "可行性研究", "立项", "预公告", "需求公示", "意向公开", "勘察",
              "设计招标", "设计项目", "环评", "用地预审", "概算", "评审专家征集", "征集公告"]),
    ("招标", ["招标", "采购", "磋商", "谈判", "询价", "比选", "遴选", "招商", "征集", "拍卖",
              "竞价", "挂牌", "出让", "招募", "报名", "投标邀请"]),
]

# 默认关键词（类关键词：一组同义词命中任一词即收录；可被 sources_config.json 的 keywords 覆盖）
DEFAULT_KEYWORDS = [
    {"group": "信息化类", "words": ["信息化建设", "数字化", "数据平台", "智慧城市", "数字政府", "系统集成", "数字化转型", "政务云", "云计算", "大数据", "数据中心", "数据中台", "数据治理", "信创", "国产化替代", "软件平台", "软件开发", "业务系统", "管理系统", "信息化项目", "网络安全", "等保", "机房建设", "物联网", "工业互联网", "数字孪生", "一网统管", "城市大脑", "指挥中心", "调度中心", "综合布线"]},
    {"group": "智能化类", "words": ["智能化工程", "弱电智能化", "智慧园区", "智慧楼宇", "安防监控", "AI应用", "人工智能", "算力", "token", "智慧校园", "智慧医院", "智慧交通", "智慧文旅", "智慧社区", "智慧场馆", "智能楼宇", "楼宇自控", "视频监控", "门禁", "人脸识别", "智能安防", "大模型", "智能体", "机器学习", "深度学习", "机器人", "数字人", "边缘计算", "AIoT", "智慧停车", "智能照明"]},
    {"group": "音视频类", "words": ["音视频", "视频会议", "会议室改造", "音响扩声", "多媒体", "音频", "音响", "扩声", "会议", "舞台机械", "灯光", "投影", "视频", "LED", "显示", "声光电", "运维", "维保", "会议系统", "无纸化会议", "同声传译", "舞台灯光", "显示屏", "拼接屏", "小间距", "广播", "公共广播", "信息发布", "排队叫号", "录播", "演播室", "导览", "教学一体机", "智慧黑板", "电子班牌", "触控一体机", "调音台", "功放"]},
    {"group": "场景", "words": ["寺庙", "道观", "酒店", "科学馆", "科技馆", "博物馆", "美术馆", "三馆", "展厅", "音乐厅", "礼堂", "阶梯教室", "多功能厅", "报告厅", "会议室", "体育馆", "游泳馆", "文化馆", "图书馆", "档案馆", "规划馆", "展览馆", "纪念馆", "剧院", "演艺中心", "文化中心", "游客中心", "景区", "教堂", "清真寺", "政务大厅", "办事大厅", "商业综合体", "写字楼", "机场", "车站", "地铁"]},
]

# ============ 省份过滤（标题文本匹配） ============
PROVINCES = {
    "广东": ["广东", "广州", "深圳", "珠海", "汕头", "佛山", "韶关", "湛江", "肇庆",
            "江门", "茂名", "惠州", "梅州", "汕尾", "河源", "阳江", "清远", "东莞",
            "中山", "潮州", "揭阳", "云浮"],
    "浙江": ["浙江", "杭州", "宁波", "温州", "嘉兴", "湖州", "绍兴", "金华", "衢州",
            "舟山", "台州", "丽水"],
    "江苏": ["江苏", "南京", "无锡", "徐州", "常州", "苏州", "南通", "连云港", "淮安",
            "盐城", "扬州", "镇江", "泰州", "宿迁"],
    "山东": ["山东", "济南", "青岛", "淄博", "枣庄", "东营", "烟台", "潍坊", "济宁",
            "泰安", "威海", "日照", "临沂", "德州", "聊城", "滨州", "菏泽"],
    "山西": ["山西", "太原", "大同", "阳泉", "长治", "晋城", "朔州", "晋中", "运城", "忻州", "临汾", "吕梁"],
    "福建": ["福建", "福州", "厦门", "莆田", "三明", "泉州", "漳州", "南平", "龙岩", "宁德"],
    "海南": ["海南", "海口", "三亚", "三沙", "儋州", "五指山", "文昌", "琼海", "万宁", "东方",
            "定安", "屯昌", "澄迈", "临高", "白沙", "昌江", "乐东", "陵水", "保亭", "琼中"],
    "北京": ["北京", "北京市", "东城", "西城", "朝阳", "海淀", "丰台", "石景山", "门头沟", "房山", "通州", "顺义", "昌平", "大兴", "怀柔", "平谷", "密云", "延庆"],
    "上海": ["上海", "上海市", "黄浦", "徐汇", "长宁", "静安", "普陀", "虹口", "杨浦", "闵行", "宝山", "嘉定", "浦东", "金山", "松江", "青浦", "奉贤", "崇明"],
    "天津": ["天津", "天津市", "和平", "河东", "河西", "南开", "红桥", "东丽", "西青", "津南", "北辰", "武清", "宝坻", "滨海", "宁河", "静海", "蓟州"],
    "重庆": ["重庆", "重庆市", "渝中", "大渡口", "江北", "沙坪坝", "九龙坡", "南岸", "北碚", "渝北", "巴南", "涪陵", "长寿", "江津", "合川", "永川", "南川", "綦江", "大足", "璧山", "万州", "黔江"],
    "安徽": ["安徽", "合肥", "芜湖", "蚌埠", "淮南", "马鞍山", "淮北", "铜陵", "安庆", "黄山", "滁州", "阜阳", "宿州", "六安", "亳州", "池州", "宣城"],
    "宁夏": ["宁夏", "银川", "石嘴山", "吴忠", "固原", "中卫"],
    "湖北": ["湖北", "武汉", "黄石", "十堰", "宜昌", "襄阳", "鄂州", "荆门", "孝感", "荆州", "黄冈", "咸宁", "随州", "恩施", "仙桃", "潜江", "天门", "神农架"],
    "黑龙江": ["黑龙江", "哈尔滨", "齐齐哈尔", "鸡西", "鹤岗", "双鸭山", "大庆", "伊春", "佳木斯", "七台河", "牡丹江", "黑河", "绥化", "大兴安岭"],
    "吉林": ["吉林", "长春", "四平", "辽源", "通化", "白山", "松原", "白城", "延边"],
    "辽宁": ["辽宁", "沈阳", "大连", "鞍山", "抚顺", "本溪", "丹东", "锦州", "营口", "阜新", "辽阳", "盘锦", "铁岭", "朝阳", "葫芦岛"],
    "河北": ["河北", "石家庄", "唐山", "秦皇岛", "邯郸", "邢台", "保定", "张家口", "承德", "沧州", "廊坊", "衡水"],
    "江西": ["江西", "南昌", "景德镇", "萍乡", "九江", "新余", "鹰潭", "赣州", "吉安", "宜春", "抚州", "上饶"],
    "湖南": ["湖南", "长沙", "株洲", "湘潭", "衡阳", "邵阳", "岳阳", "常德", "张家界", "益阳", "郴州", "永州", "怀化", "娄底", "湘西"],
    "四川": ["四川", "成都", "自贡", "攀枝花", "泸州", "德阳", "绵阳", "广元", "遂宁", "内江", "乐山", "南充", "眉山", "宜宾", "广安", "达州", "雅安", "巴中", "资阳", "阿坝", "甘孜", "凉山"],
    "贵州": ["贵州", "贵阳", "六盘水", "遵义", "安顺", "毕节", "铜仁", "黔西南", "黔东南", "黔南"],
    "云南": ["云南", "昆明", "曲靖", "玉溪", "保山", "昭通", "丽江", "普洱", "临沧", "楚雄", "红河", "文山", "西双版纳", "大理", "德宏", "怒江", "迪庆"],
    "陕西": ["陕西", "西安", "铜川", "宝鸡", "咸阳", "渭南", "延安", "汉中", "榆林", "安康", "商洛"],
    "甘肃": ["甘肃", "兰州", "嘉峪关", "金昌", "白银", "天水", "武威", "张掖", "平凉", "酒泉", "庆阳", "定西", "陇南", "临夏", "甘南"],
    "青海": ["青海", "西宁", "海东", "海北", "黄南", "果洛", "玉树", "海西"],
    "新疆": ["新疆", "乌鲁木齐", "克拉玛依", "吐鲁番", "哈密", "昌吉", "博尔塔拉", "巴音郭楞", "阿克苏", "克孜勒苏", "喀什", "和田", "伊犁", "塔城", "阿勒泰"],
    "内蒙古": ["内蒙古", "呼和浩特", "包头", "乌海", "赤峰", "通辽", "鄂尔多斯", "呼伦贝尔", "巴彦淖尔", "乌兰察布", "兴安", "锡林郭勒", "阿拉善"],
    "广西": ["广西", "南宁", "柳州", "桂林", "梧州", "北海", "防城港", "钦州", "贵港", "玉林", "百色", "贺州", "河池", "来宾", "崇左"],
    "河南": ["河南", "郑州", "开封", "洛阳", "平顶山", "安阳", "鹤壁", "新乡", "焦作", "濮阳", "许昌", "漯河", "三门峡", "南阳", "商丘", "信阳", "周口", "驻马店", "济源"],
    "西藏": ["西藏", "拉萨", "日喀则", "昌都", "林芝", "山南", "那曲", "阿里"],
}

# ============ 用户自定义源配置 ============
# sources_config.json：公开配置（存于 GitHub 仓库，用户可自助编辑/提交）
#   version 2 结构: {"version":2,"settings":{...},"keywords":[...],"sources":[...]}
# sources_config.local.json：本地敏感配置（cookies 等，不上传，不公开）
PUBLIC_CONFIG = "sources_config.json"
LOCAL_CONFIG = "sources_config.local.json"


def pull_custom_config(root: str):
    """启动时从 GitHub 拉取最新 sources_config.json 覆盖本地，实现用户自助添加即时生效。"""
    config_path = os.path.join(root, "scripts", "config.json")
    if not os.path.exists(config_path):
        return
    try:
        cfg = json.load(open(config_path, encoding="utf-8"))
        token, repo = cfg.get("github_token"), cfg.get("github_repo")
        branch = cfg.get("github_branch", "main")
        if not (token and repo):
            return
        url = f"https://api.github.com/repos/{repo}/contents/{PUBLIC_CONFIG}?ref={branch}"
        req = urllib.request.Request(url, headers={
            "Authorization": f"Bearer {token}", "User-Agent": "bidding-crawler",
            "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=12) as resp:
            meta = json.loads(resp.read().decode("utf-8"))
            content = base64.b64decode(meta["content"]).decode("utf-8")
            with open(os.path.join(root, PUBLIC_CONFIG), "w", encoding="utf-8") as f:
                f.write(content)
            print("[config] 已从 GitHub 拉取 sources_config.json")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            print("[config] GitHub 无 sources_config.json，使用本地配置")
        else:
            print(f"[config] 拉取失败: HTTP {e.code}")
    except Exception as e:  # noqa: BLE001
        print(f"[config] 拉取失败: {e}")


def normalize_legacy(data):
    """旧版 sites-config.json 兼容映射：biddingSites / mediaSites / mediaKeywordList → v2 结构。
    与 admin.html 的 normalizeLegacy 保持一致；仅当旧格式存在且无 sources 时执行。"""
    if not isinstance(data, dict):
        return data
    if (data.get("biddingSites") or data.get("mediaSites") or data.get("mediaKeywordList")) and not data.get("sources"):
        out = {"version": 2, "settings": dict(data.get("settings") or {}),
               "keywords": [], "sources": [], "regions": []}
        if isinstance(data.get("dateRangeDays"), (int, float)):
            out["settings"]["date_range_days"] = int(data["dateRangeDays"])
        sites = list(data.get("biddingSites") or []) + list(data.get("mediaSites") or [])
        for i, s in enumerate(sites or []):
            if not isinstance(s, dict):
                continue
            ptype = s.get("parseType") or "css"
            parse = {"type": ptype}
            if ptype == "css":
                parse["item"] = s.get("item") or s.get("itemSelector") or ""
                parse["title"] = s.get("title") or s.get("titleSelector") or "a"
                parse["date"] = s.get("date") or s.get("dateSelector") or ""
                parse["link"] = s.get("link") or s.get("linkSelector") or "a"
                parse["link_prefix"] = s.get("linkPrefix") or s.get("link_prefix") or ""
            elif ptype == "regex":
                parse["pattern"] = s.get("pattern") or ""
            elif ptype == "api_json":
                parse["api_url"] = s.get("apiUrl") or s.get("listUrl") or s.get("list_url") or ""
                parse["title_field"] = s.get("titleField") or "title"
                parse["date_field"] = s.get("dateField") or "releaseTime"
                parse["link_field"] = s.get("linkField") or ""
                parse["link_prefix"] = s.get("linkPrefix") or s.get("link_prefix") or ""
            out["sources"].append({
                "key": s.get("key") or f"src_{i + 1}_{int(time.time() * 1000):x}",
                "name": s.get("name") or s.get("siteName") or f"网站{i + 1}",
                "kind": s.get("kind") or "自定义",
                "list_url": s.get("listUrl") or s.get("list_url") or s.get("url") or "",
                "page_depth": s.get("pageDepth") or 1,
                "stage": s.get("stage") or "公告",
                "filter": s.get("filter", True),
                "parse": parse,
            })
        kw = data.get("mediaKeywordList") or data.get("keywordList") or data.get("keywords") or []
        for i, g in enumerate(kw or []):
            if isinstance(g, str):
                out["keywords"].append({"group": f"组{i + 1}", "words": [g]})
            elif isinstance(g, dict) and g.get("group"):
                out["keywords"].append({"group": g["group"], "words": g.get("words") or []})
            elif isinstance(g, dict):
                out["keywords"].append({"group": f"组{i + 1}", "words": g.get("words") or [g]})
        return out
    return data


def load_board_config(root: str):
    """读取全局配置：settings（日期范围/阶段多选/AI 探测开关）+ keywords + custom sources。
    本地 sources_config.local.json 可携带 cookies 与自动探测回填的选择器（detected_selectors）。
    兼容旧版 sites-config.json（biddingSites / mediaSites / mediaKeywordList）。"""
    settings = dict(DEFAULT_SETTINGS)
    keywords = [dict(k) for k in DEFAULT_KEYWORDS]
    custom_sources = []
    public_path = os.path.join(root, PUBLIC_CONFIG)
    if os.path.exists(public_path):
        try:
            data = json.load(open(public_path, encoding="utf-8"))
            data = normalize_legacy(data)
            if isinstance(data, dict):
                if isinstance(data.get("settings"), dict):
                    settings.update({k: v for k, v in data["settings"].items() if v is not None})
                if isinstance(data.get("keywords"), list) and data["keywords"]:
                    keywords = [dict(k) for k in data["keywords"]]
                if isinstance(data.get("sources"), list):
                    custom_sources = data["sources"]
        except Exception as e:  # noqa: BLE001
            print(f"[config] 解析 {PUBLIC_CONFIG} 失败: {e}")
    # 兼容旧版结构：只含 sources 数组
    if not custom_sources:
        try:
            data = json.load(open(public_path, encoding="utf-8"))
            if isinstance(data, list):
                custom_sources = data
        except Exception:  # noqa: BLE001
            pass
    # 本地敏感配置（cookies + 自动探测回填的选择器）
    local_path = os.path.join(root, LOCAL_CONFIG)
    cookies = {}
    detected = {}
    if os.path.exists(local_path):
        try:
            ldata = json.load(open(local_path, encoding="utf-8"))
            cookies = ldata.get("cookies", {}) or {}
            detected = ldata.get("detected_selectors", {}) or {}
            if isinstance(ldata.get("settings"), dict):
                # 本地可覆盖 AI 探测总开关等设置
                for k, v in ldata["settings"].items():
                    if v is not None:
                        settings[k] = v
        except Exception:  # noqa: BLE001
            pass
    for s in custom_sources:
        s["kind"] = s.get("kind", "自定义")
        key = s.get("key", "")
        if key in cookies and isinstance(cookies[key], str) and cookies[key]:
            s["cookies"] = cookies[key]
        # 自动探测回填：合并到该站点的 parse（站点仍无选择器时生效）
        if key in detected and isinstance(detected[key], dict):
            s["_detected_parse"] = detected[key]
    return settings, keywords, custom_sources


_SESSION_CACHE: dict = {}

def _get_cached_session(url: str) -> "requests.Session":
    """按域名缓存 requests.Session，复用 TCP 连接。
    解决 cg.shenzhenmc.com 等站点 TCP 首连常卡死（>6s）但会话复用后 0.3s 响应的问题；
    不同站点隔离，避免 Cookie 状态串扰。"""
    try:
        host = urlparse(url).netloc or "default"
    except Exception:  # noqa: BLE001
        host = "default"
    if host not in _SESSION_CACHE:
        s = requests.Session()
        adapter = requests.adapters.HTTPAdapter(max_retries=0)
        s.mount("http://", adapter)
        s.mount("https://", adapter)
        _SESSION_CACHE[host] = s
    return _SESSION_CACHE[host]


def fetch_with_requests(url: str, cookies: str = None, retries: int = 3) -> str:
    """基于 requests 的抓取，支持 Cookie 头（登录源）与完整浏览器头。
    单域名限速（1200-2200ms）+ 指数退避重试（403/429/5xx/超时等）。
    禁用连接级重试（max_retries=0），避免南网等站点在 TCP/TLS 阶段无限重连拖时间。
    深圳地铁 cg.shenzhenmc.com：实测响应 0.3s 但 TCP 首连常卡死（>6s），单独加大超时与重试。"""
    domain_delay(url)
    headers = dict(BROWSER_HEADERS)
    if "bidding.csg.cn" in url:
        headers["Referer"] = "https://www.bidding.csg.cn/"
    if cookies:
        headers["Cookie"] = cookies
    _timeout = 6
    if "shenzhenmc.com" in url:
        _timeout = 3  # 快速熔断：3秒超时，1次重试
        retries = 1
    session = _get_cached_session(url)
    last = None
    for attempt in range(1, retries + 1):
        try:
            resp = session.get(url, headers=headers, timeout=_timeout, verify=False)
            resp.raise_for_status()
            if resp.encoding is None or resp.encoding.lower() in ("iso-8859-1",):
                resp.encoding = "utf-8"
            return resp.text
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt < retries:
                time.sleep(min(8, 2 ** attempt) + random.uniform(0, 0.5))
    raise last


BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
}


def fetch(url: str, retries: int = 3) -> str:
    """带完整浏览器头与指数退避重试的抓取；南网等站点对 urllib 特征会随机拦截。"""
    domain_delay(url)
    last = None
    for attempt in range(1, retries + 1):
        headers = dict(BROWSER_HEADERS)
        if "bidding.csg.cn" in url:
            headers["Referer"] = "https://www.bidding.csg.cn/"
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=12) as resp:
                data = resp.read()
                return data.decode("utf-8", errors="replace") if isinstance(data, bytes) else data
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt < retries:
                time.sleep(min(8, 2 ** attempt) + random.uniform(0, 0.5))
    raise last


# 各源解析正则
RE_CCGP = re.compile(
    r'<a href="\./(\d{6})/t(\d{8})_(\d+)\.htm"[^>]*title="([^"]*)"',
    re.IGNORECASE,
)
RE_CSG = re.compile(
    r'<li><span class="Right"><a href="[^"]*"[^>]*>[^<]*</a>\s*\|[^<]*<span[^>]*>'
    r'([0-9-]{10})</span></span><span\s*class="num"><i>\d+</i></span>'
    r'<a[^>]*class="Blue">([^<]*)</a>.*?<a href="([^"]*\.jhtml)"[^>]*>([^<]*)</a></li>',
    re.S,
)


def abs_url(list_url: str, href: str, link_prefix: str = "") -> str:
    """把相对链接拼接为绝对链接（404 修复）：
    已带 http(s) 原样返回；// 协议相对补 https:；优先用 link_prefix；
    否则用 list_url 的域名/目录自动拼接。"""
    if not href:
        return ""
    href = href.strip()
    if href.startswith(("http://", "https://")):
        return href
    if href.startswith("//"):
        return "https:" + href
    if link_prefix:
        base = link_prefix.rstrip("/")
        if not base:
            return href
        h = href[2:] if href.startswith("./") else href
        return base + (h if h.startswith("/") else "/" + h.lstrip("/"))
    try:
        return urljoin(list_url or "", href)
    except Exception:  # noqa: BLE001
        return href


def is_dynamic_page(html: str) -> bool:
    """检测 JS 动态渲染页面（SPA）：静态爬虫拿不到列表内容 → 直接跳过，不消耗任何积分。"""
    if not html:
        return True
    low = html.lower()
    # 服务端模板占位符（Vue/{{ }} 未渲染）：链接文本是占位表达式，说明静态 HTML 无真实列表
    placeholder_links = len(re.findall(r'<a[^>]*>[^<]*\{\{', html))
    if placeholder_links >= 3:
        return True
    # SPA 框架特征
    has_framework = any(k in low for k in [
        "id=\"app\"", "id='app'", "id=\"root\"", "id='root'", "__nuxt__", "__next__",
        "__initial_state__", "__preloaded_state__", "createapp(", "reactdom", "ng-app", "ng-app",
    ])
    if not has_framework:
        return False
    # 若页面上已有可解析的静态链接，则不是纯动态页
    href_count = len(re.findall(r'<a[^>]+href=["\']', html, re.I))
    return href_count < 3


# 启发式选择器探测（不调用 LLM，0 积分）：空选择器时尝试常见列表结构
COMMON_ITEM_SELECTORS = [
    "ul.list > li", ".list > li", "ul.news-list > li", ".news-list > li",
    ".item-list li", ".article-list li", ".list li", "table tbody tr",
    "table tr", "ul > li", "li",
]
COMMON_TITLE_SELECTORS = ["a[title]", "h3 a", "h4 a", ".title a", "a.link", "a"]
COMMON_DATE_SELECTORS = [".date", ".time", "span.date", ".t", "em", "td:last-child"]


def auto_detect_selectors(html: str, list_url: str):
    """启发式探测 item/title/date/link 选择器。返回 dict 或 None（探测失败）。
    纯规则实现，不调用大模型，不消耗积分。"""
    soup = BeautifulSoup(html, "lxml")
    for item_sel in COMMON_ITEM_SELECTORS:
        try:
            nodes = soup.select(item_sel)
        except Exception:  # noqa: BLE001
            continue
        if not nodes:
            continue
        for t_sel in COMMON_TITLE_SELECTORS:
            valid = 0
            for node in nodes[:10]:
                a = node.select_one(t_sel) if t_sel else node.find("a")
                if a is None:
                    a = node.find("a")
                if a is None:
                    continue
                title = a.get_text(strip=True)
                href = a.get("href") or ""
                if title and href and "{{" not in title:
                    valid += 1
            if valid >= 3:
                d_sel = ""
                for cand in COMMON_DATE_SELECTORS:
                    hits = sum(1 for node in nodes[:10] if node.select_one(cand))
                    if hits >= 3:
                        d_sel = cand
                        break
                return {"item": item_sel, "title": t_sel, "date": d_sel,
                        "link": t_sel}
    return None


def dynamic_depth(days: int):
    """按回溯天数决定每源翻页深度（页数上限）。API 单窗口 total 封顶 1000（size=100 → 20 页），
    25 页保证覆盖；提前停逻辑（0 新增）会在翻出日期范围时截断，不浪费请求。
    窗口大于 7 天时加深翻页，确保全国地方公告能翻到更早的直辖市/省份数据。"""
    if days <= 7:
        return 25
    if days <= 30:
        return 60
    return 120


def _is_404(exc) -> bool:
    """判断异常是否为 404（翻页到底，栏目正常结束；不算站点故障）。"""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code == 404
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status is not None:
        return status == 404
    return "404" in str(exc)


def parse_source(src, cutoff: str, days: int = 7):
    """抓取内置 HTML 源（ccgp/csg），返回条目列表。
    - 翻页 + 时间熔断：本页无新增（公告全部早于收集时间范围）即停；
    - 单站点 800 条上限；连续 3 次请求失败跳过站点；
    - 日志打印：站点名 / 第X页 / 本页条数 / 停止原因。"""
    base = src["base"].rstrip("/") + "/"
    use_requests = src.get("use_requests", False)
    fetch_retries = src.get("retries", 3)
    page_depth = int(src.get("page_depth", 1) or 1)
    if src["key"] == "ccgp":
        page_depth = dynamic_depth(days)
    name = src.get("name", src["key"])
    items = []
    consec_fail = 0
    for code, stage in src["columns"]:
        col_url = base + code + "/"
        reached_max = True
        for page in range(1, page_depth + 1):
            if len(items) >= 800:
                _log(f"\033[33m[采集] 站点「{name}」：到达单站点上限800条，停止采集\033[0m")
                return items
            url = col_url if page == 1 else f"{col_url}index_{page}.htm"
            try:
                html = fetch_with_requests(url, retries=fetch_retries) if use_requests else fetch(url, retries=fetch_retries)
            except Exception as exc:  # noqa: BLE001
                if _is_404(exc):
                    _log(f"[采集] 站点「{name}」：第{page}页不存在(404)，该栏目翻页结束")
                    reached_max = False
                    break
                consec_fail += 1
                _log(f"\033[31m[采集] 站点「{name}」：第{page}页请求失败（连续 {consec_fail}/3）：{exc}\033[0m")
                if consec_fail >= 3:
                    _log(f"\033[31m[采集] 站点「{name}」：连续3次请求失败，跳过该站点\033[0m")
                    return items
                continue
            consec_fail = 0
            page_start = len(items)
            if src["key"] == "ccgp":
                for m in RE_CCGP.finditer(html):
                    _month, date_str, doc_id, title = m.groups()
                    if date_str < cutoff:
                        continue
                    rel = f"./{_month}/t{date_str}_{doc_id}.htm"
                    items.append({
                        "title": title.strip(),
                        "url": col_url + rel[2:],
                        "date": f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:]}",
                        "stage": stage,
                    })
            elif src["key"] == "csg":
                for m in RE_CSG.finditer(html):
                    date_str, buyer, href, title = m.groups()
                    if date_str.replace("-", "") < cutoff:
                        continue
                    if not href.startswith("http"):
                        href = "https://www.bidding.csg.cn" + href
                    items.append({
                        "title": title.strip(),
                        "url": href,
                        "date": date_str,
                        "stage": stage,
                        "buyer": buyer.strip(),
                    })
            new_count = len(items) - page_start
            _log(f"[采集] 站点「{name}」：第{page}页 | 本页解析 {new_count} 条")
            # 时间熔断：本页无新增（全部早于 cutoff）→ 终止该栏目翻页
            if new_count == 0:
                _log(f"\033[33m[采集] 站点「{name}」：本页公告均早于收集时间范围，触发时间熔断停止采集\033[0m")
                reached_max = False
                break
        if reached_max and page_depth > 1:
            _log(f"[采集] 站点「{name}」栏目「{stage}」：到达最大翻页数（{page_depth}页）停止采集")
        # 栏目间随机延时，规避反爬
        time.sleep(0.5 + random.random() * 0.7)
    return items


def fetch_api_json(url: str, body: dict, retries: int = 3, form: bool = False, referer: str = "",
                   sign_key: str = ""):
    """POST JSON 接口抓取（深圳公共资源交易中心模式）。
    form=True 时以 application/x-www-form-urlencoded 提交（webBuilder 系列接口）。
    sign_key 非空时启用福建式签名：body 注入毫秒时间戳 ts，
    对排除空值后的参数按 key 大写排序拼接（对象/数组用 JSON 序列化），
    计算 MD5(密钥+拼接串) 小写作 portal-sign 头。"""
    # API 接口不需要模拟浏览器节奏，缩短同域间隔（0.3-0.6s）以加速高密度分段抓取
    domain_delay(url, 0.3, 0.6)
    headers = dict(BROWSER_HEADERS)
    if form:
        headers.update({"Content-Type": "application/x-www-form-urlencoded"})
        if referer:
            headers["Referer"] = referer
        payload = body
    else:
        headers.update({"Content-Type": "application/json",
                        "Referer": referer or "https://www.szggzy.com/xxgk/list.html"})
        payload = json.dumps(body)
    if sign_key:
        ts = int(time.time() * 1000)
        if form:
            body["ts"] = ts
            payload = body
        else:
            body = dict(body)
            body["ts"] = ts
            payload = json.dumps(body)
        # 排除空值后签名
        p = {k: v for k, v in body.items() if v not in ("", None)}
        concat = ""
        for k in sorted(p.keys(), key=lambda k: k.upper()):
            v = p[k]
            concat += k + (json.dumps(v, separators=(",", ":")) if isinstance(v, (dict, list)) else str(v))
        headers["portal-sign"] = hashlib.md5((sign_key + concat).encode()).hexdigest().lower()
    last = None
    for attempt in range(1, retries + 1):
        try:
            resp = requests.post(url, headers=headers, data=payload, timeout=12, verify=False)
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt < retries:
                time.sleep(min(8, 2 ** attempt) + random.uniform(0, 0.5))
    raise last


def _search_szggzy_keywords(src, cutoff: str, end_date: str, keywords=None):
    """深圳公共资源交易中心：接口 title 关键词搜索模式。
    2026-11-09 起启用：用户要求只收录与关键词相关的公告。原按 3 天分段全量拉取
    在 30 天窗口会产出上万条无关公告（土地/产权/拍卖等），且翻页 400+ 页耗时超限。
    改为对相关频道（政府采购/建设工程）逐个关键词 title 搜索，接口层只返回标题含关键词的公告。
    返回与 parse_szggzy 相同结构的条目列表。"""
    api_url = src["api_url"]
    name = src.get("name", src.get("key", "szggzy"))
    channels = [2850, 2851]  # 政府采购 / 建设工程（用户业务最相关；土地矿业/产权/拍卖等不收录）
    max_pages = 4
    items = []
    seen = set()
    words = []
    for g in (keywords or []):
        for w in g.get("words", []) or []:
            if w and w not in words:
                words.append(w)
    cutoff_num = cutoff.replace("-", "")
    end_plus = (datetime.strptime(end_date, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
    consec_fail = 0
    for ch in channels:
        ch_name = src["channel_names"].get(ch, str(ch))
        for kw in words:
            page = 0
            while page < max_pages:
                body = {
                    "channelId": ch,
                    "fields": [],
                    "title": kw,
                    "releaseTimeBegin": cutoff,
                    "releaseTimeEnd": end_plus,
                    "page": page,
                    "size": 100,
                }
                try:
                    data = fetch_api_json(api_url, body)
                except Exception as exc:  # noqa: BLE001
                    consec_fail += 1
                    _log(f"\033[31m[采集] 站点「{name}」[{ch_name}][关键词:{kw}]第{page}页请求失败（连续 {consec_fail}/3）：{exc}\033[0m")
                    if consec_fail >= 3:
                        _log(f"\033[31m[采集] 站点「{name}」：连续3次请求失败，跳过该站点\033[0m")
                        return items
                    break
                consec_fail = 0
                content = (data or {}).get("data", {}).get("content", []) or []
                if not content:
                    break
                page_new = 0
                for it in content:
                    title = it.get("title") or ""
                    if not title:
                        continue
                    date = str(it.get("releaseTime") or "")[:10]
                    if date and date.replace("-", "") < cutoff_num:
                        continue
                    key = (title.strip(), date)
                    if key in seen:
                        continue
                    seen.add(key)
                    page_new += 1
                    # 优先用 contentId 构造新站标准链接（避免 8084 非标端口被用户网络拦截）
                    cid = it.get("contentId") or it.get("id") or ""
                    href = f"https://www.szggzy.com/jygg/details.html?contentId={cid}" if cid else (it.get("linkTo") or "")
                    if href and not href.startswith("http"):
                        href = "https://www.szggzy.com/" + href.lstrip("/")
                    # 兜底：如果 href 仍是 8084 旧链接且无 cid，丢弃该条目
                    if "zfcg.szggzy.com:8084" in href and not cid:
                        continue
                    items.append({
                        "title": title.strip(),
                        "url": href,
                        "date": date,
                        "stage": src["channel_names"].get(ch, "公告"),
                        "area": (it.get("areaName") or "") if isinstance(it, dict) else "",
                        "channel": ch_name,
                    })
                _log(f"[采集] 站点「{name}」[{ch_name}][关键词:{kw}]第{page}页 | 本页解析 {page_new} 条")
                if page_new == 0:
                    break
                page += 1
                time.sleep(0.2 + random.random() * 0.3)
    return items


def parse_szggzy(src, cutoff: str, end_date: str, days: int = 7, keywords=None):
    """深圳公共资源交易中心 JSON API 源。日期范围用接口参数精确控制，分页拉取。
    回溯天数大时按周分段深挖（深圳接口支持 releaseTimeBegin/End，逐段翻页可覆盖更久历史）；
    单段内翻页直到本页 0 新增或覆盖到段首。
    - 后台表单「最多翻页数」（parse.api_max_pages / 顶层 api_max_pages / page_depth）可覆盖默认深度；
    - 段级上限 1000 条（本段采满跳到下一段，不漏靠前段）；站点级上限 5000 条；连续 3 次请求失败跳过站点；日志打印 站点/段/第X页/本页条数/停止原因。"""
    api_url = src["api_url"]
    name = src.get("name", src.get("key", "szggzy"))
    # 关键词过滤模式下直接用接口 title 搜索（只收标题含关键词的公告，速度快、无无关数据）
    if keywords:
        return _search_szggzy_keywords(src, cutoff, end_date, keywords)
    parse = dict(src.get("parse") or {})
    max_pages = int(parse.get("api_max_pages") or src.get("api_max_pages") or src.get("page_depth")
                    or dynamic_depth(days) or 5)
    items = []
    consec_fail = 0
    cutoff_num = cutoff.replace("-", "")
    # 分段：统一按 3 天一段（深市源数据极密，政府采购频道 3 天可达 500-1000 条；
    # 7 天段会触发 API 单窗口 1000 条封顶/800 条上限，导致窗口内靠前的公告被挤出）。
    # 小段让每段数据量落在 800 条上限内或接近，翻到段起点日期即时间熔断，不漏靠前公告。
    segments = []
    step = 3
    seg_end = end_date
    seg_begin = (datetime.strptime(end_date, "%Y-%m-%d") - timedelta(days=step - 1)).strftime("%Y-%m-%d")
    while seg_begin >= cutoff:
        segments.append((seg_begin, seg_end))
        seg_end = (datetime.strptime(seg_begin, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
        seg_begin = (datetime.strptime(seg_begin, "%Y-%m-%d") - timedelta(days=step)).strftime("%Y-%m-%d")
    if seg_begin < cutoff:
        last = (datetime.strptime(seg_end, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
        if last >= cutoff:
            segments.append((cutoff, last))
    for ch in src.get("channels", []):
        ch_name = src["channel_names"].get(ch, str(ch))
        for seg_begin, seg_end in segments:
            seg_seen = set()
            seg_items = 0
            page = 0
            reached_max = True
            while page < max_pages:
                # 段级上限：本段已满则跳到下一段（不遗漏靠前的段，如红山这类进行中项目）
                if seg_items >= 1000:
                    _log(f"\033[33m[采集] 站点「{name}」[{ch_name}]段[{seg_begin}~{seg_end}]：本段达到1000条上限，继续下一段\033[0m")
                    break
                # 站点级上限：整个站点总量保护，防止数据爆炸（用户要求收录全，按 20000 保护）
                if len(items) >= 20000:
                    _log(f"\033[33m[采集] 站点「{name}」：到达单站点上限20000条，停止采集\033[0m")
                    return items
                body = {
                    "channelId": ch,
                    "fields": [],
                    "title": None,
                    "releaseTimeBegin": seg_begin,          # YYYY-MM-DD
                    # 注意：szggzy API 的 releaseTimeEnd 是排他上限（实际匹配 releaseTime <= end 当日 00:00）。
                    # 传 seg_end 次日才能覆盖 seg_end 全天数据，否则当天大部分公告（如晚上发布）会被漏掉。
                    "releaseTimeEnd": (datetime.strptime(seg_end, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d"),
                    "page": page,
                    "size": 100,
                }
                try:
                    data = fetch_api_json(api_url, body)
                except Exception as exc:  # noqa: BLE001
                    consec_fail += 1
                    _log(f"\033[31m[采集] 站点「{name}」段[{seg_begin}~{seg_end}]第{page}页请求失败（连续 {consec_fail}/3）：{exc}\033[0m")
                    if consec_fail >= 3:
                        _log(f"\033[31m[采集] 站点「{name}」：连续3次请求失败，跳过该站点\033[0m")
                        return items
                    break
                consec_fail = 0
                content = (data or {}).get("data", {}).get("content", []) or []
                if not content:
                    _log(f"[采集] 站点「{name}」段[{seg_begin}~{seg_end}]：接口无更多数据，停止采集")
                    reached_max = False
                    break
                page_dates = []
                page_new = 0
                for it in content:
                    title = it.get("title") or ""
                    if not title:
                        continue
                    date = str(it.get("releaseTime") or "")[:10]
                    if date:
                        page_dates.append(date)
                    if date and date.replace("-", "") < cutoff_num:
                        continue
                    key = (title.strip(), date)
                    if key in seg_seen:
                        continue
                    seg_seen.add(key)
                    page_new += 1
                    # 优先用 contentId 构造新站标准链接（避免 8084 非标端口被用户网络拦截）
                    cid = it.get("contentId") or it.get("id") or ""
                    href = f"https://www.szggzy.com/jygg/details.html?contentId={cid}" if cid else (it.get("linkTo") or "")
                    if href and not href.startswith("http"):
                        href = "https://www.szggzy.com/" + href.lstrip("/")
                    # 兜底：如果 href 仍是 8084 旧链接且无 cid，丢弃该条目
                    if "zfcg.szggzy.com:8084" in href and not cid:
                        continue
                    items.append({
                        "title": title.strip(),
                        "url": href,
                        "date": date,
                        "stage": src["channel_names"].get(ch, "公告"),
                        "area": (it.get("areaName") or "") if isinstance(it, dict) else "",
                        "channel": src["channel_names"].get(ch, ""),
                    })
                    seg_items += 1
                _log(f"[采集] 站点「{name}」[{ch_name}]段[{seg_begin}~{seg_end}]：第{page}页 | 本页解析 {page_new} 条")
                # 本页无新增（已翻完或全是段内重复）→ 该段翻完
                if page_new == 0:
                    _log(f"\033[33m[采集] 站点「{name}」：本页无新增，触发时间熔断停止采集\033[0m")
                    reached_max = False
                    break
                # 本页所有日期都早于段起始日期 → 已翻到范围外，提前停止
                if page_dates and all(d.replace("-", "") < seg_begin.replace("-", "") for d in page_dates):
                    _log(f"\033[33m[采集] 站点「{name}」：本页公告早于收集时间范围，触发时间熔断停止采集\033[0m")
                    reached_max = False
                    break
                page += 1
                time.sleep(0.2 + random.random() * 0.3)
            if reached_max and max_pages > 1:
                _log(f"[采集] 站点「{name}」[{ch_name}]段[{seg_begin}~{seg_end}]：到达最大翻页数（{max_pages}页）停止采集")
    return items


def save_detected_selector(root: str, key: str, parse: dict):
    """把自动探测成功的选择器回填到本地配置 sources_config.local.json，下次采集直接复用（0 积分）。
    线程安全：并发采集时多个源可能同时写本地配置。"""
    with _SELECTOR_LOCK:
        local_path = os.path.join(root, LOCAL_CONFIG)
        data = {}
        if os.path.exists(local_path):
            try:
                data = json.load(open(local_path, encoding="utf-8"))
            except Exception:  # noqa: BLE001
                data = {}
        detected = data.get("detected_selectors", {}) or {}
        detected[key] = parse
        data["detected_selectors"] = detected
        try:
            with open(local_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            return True
        except Exception:  # noqa: BLE001
            return False


def parse_custom_source(src, cutoff: str, root: str = "", auto_detect: bool = True):
    """通用源解析：CSS 选择器（bs4）/ 正则 / JSON-API，可选 Cookie 与分页。
    返回 (items, stats)；stats 含成功/失败条数、静态/动态标记、AI 调用次数、探测与复用标记。
    - 手填完整选择器：直接解析，0 AI 调用；
    - 选择器为空且开关开启：启发式探测一次并回填本地配置，下次复用（0 积分，不调 LLM）；
    - 选择器为空且开关关闭：直接跳过；
    - JS 动态渲染页面：红色提示跳过，禁止反复探测。"""
    stats = {"ok": 0, "fail": 0, "dynamic": False, "ai_calls": 0,
             "detected": False, "skipped": False, "reused": False}
    list_url = src.get("list_url") or ""
    if not list_url and src.get("type") != "api":
        return [{"error": f"{src.get('name','?')}: 缺少 list_url"}], stats
    parse = dict(src.get("parse") or {})
    # 自动探测回填的选择器优先复用（本地已存，不消耗积分）
    detected_parse = src.get("_detected_parse") or {}
    ptype = parse.get("type", "css")
    if ptype == "api_json":
        end_date = datetime.now().strftime("%Y-%m-%d")
        items = _parse_api_json_custom(src, cutoff, end_date)
        stats["ok"] = sum(1 for it in items if "error" not in it)
        stats["fail"] = sum(1 for it in items if "error" in it)
        return items, stats
    page_depth = int(src.get("page_depth", 1) or 1)
    page_pattern = src.get("page_url_pattern", "") or ""
    default_stage = src.get("stage", "公告")
    link_prefix = parse.get("link_prefix", "") or ""
    items = []
    # 站点域名（404 修复：相对链接用它拼接）
    site_origin = ""
    try:
        pu = urlparse(list_url)
        site_origin = f"{pu.scheme}://{pu.netloc}" if pu.scheme and pu.netloc else ""
    except Exception:  # noqa: BLE001
        site_origin = ""
    # CSS 选择器完整性与探测判断
    has_full_css = ptype == "css" and bool(parse.get("item")) and bool(parse.get("title"))
    need_detect = ptype == "css" and not has_full_css
    if need_detect and detected_parse:
        parse.update({k: v for k, v in detected_parse.items() if v})
        has_full_css = bool(parse.get("item")) and bool(parse.get("title"))
        need_detect = False
        stats["reused"] = True
    if need_detect and not auto_detect:
        print(f"\033[31m[⚠ 该站点已关闭AI自动探测，选择器为空，跳过：{src.get('name','?')}，不消耗积分]\033[0m")
        stats["skipped"] = True
        return [], stats
    # 翻页抓取（page_depth=0 表示仅采集第一页；or 1 保证至少翻第一页）
    name = src.get("name", src.get("key", "?"))
    consec_fail = 0
    reached_max = True
    for page in range(1, page_depth + 1):
        if len(items) >= 800:
            _log(f"\033[33m[采集] 站点「{name}」：到达单站点上限800条，停止采集\033[0m")
            return items, stats
        url = list_url if page == 1 else (page_pattern.replace("{page}", str(page)) if page_pattern else "")
        if not url:
            reached_max = False
            break
        try:
            html = fetch_with_requests(url, src.get("cookies"))
        except Exception as exc:  # noqa: BLE001
            if _is_404(exc):
                _log(f"[采集] 站点「{name}」：第{page}页不存在(404)，该站点翻页结束")
                reached_max = False
                break
            consec_fail += 1
            _log(f"\033[31m[采集] 站点「{name}」：第{page}页请求失败（连续 {consec_fail}/3）：{exc}\033[0m")
            if consec_fail >= 3:
                _log(f"\033[31m[采集] 站点「{name}」：连续3次请求失败，跳过该站点\033[0m")
                stats["skipped"] = True
                return items, stats
            time.sleep(1.0 + random.random())
            continue
        consec_fail = 0
        # JS 动态页面检测：第一页即判断，动态直接跳过
        if page == 1 and is_dynamic_page(html):
            print(f"\033[31m[⚠ 该站点为JS动态渲染页面，静态爬虫无法解析，跳过：{src.get('name','?')}，不消耗AI积分]\033[0m")
            stats["dynamic"] = True
            stats["fail"] += 1
            return items, stats
        # 选择器为空：抓首页做启发式探测（不调 LLM，0 积分）
        if need_detect and page == 1:
            detected = auto_detect_selectors(html, list_url)
            stats["ai_calls"] += 1  # 计入一次"探测"动作（纯规则，0 积分）
            if detected:
                detected["type"] = "css"
                detected["link_prefix"] = site_origin or link_prefix
                parse.update({k: v for k, v in detected.items() if v})
                has_full_css = True
                need_detect = False
                stats["detected"] = True
                if root:
                    save_detected_selector(root, src.get("key", ""), detected)
                print(f"\033[33m[auto] 站点 {src.get('name','?')} 选择器为空，自动探测成功并回填："
                      f"item={detected.get('item','')} title={detected.get('title','')} "
                      f"date={detected.get('date','')} link={detected.get('link','')}\033[0m")
            else:
                print(f"\033[31m[auto] 站点 {src.get('name','?')} 自动探测未识别到有效列表结构，跳过，0 积分\033[0m")
                stats["fail"] += 1
                return items, stats
        page_start = len(items)
        try:
            if ptype == "css":
                items.extend(_parse_css(html, parse, link_prefix, default_stage, cutoff, list_url))
            elif ptype == "regex":
                items.extend(_parse_regex(html, parse, link_prefix, default_stage, cutoff, list_url))
            else:
                items.append({"error": f"{url}: 不支持的解析类型 {ptype}"})
                reached_max = False
                break
        except Exception as exc:  # noqa: BLE001
            items.append({"error": f"{url}: 解析失败 {exc}"})
        new_count = len(items) - page_start
        _log(f"[采集] 站点「{name}」：第{page}页 | 本页解析 {new_count} 条")
        # 时间熔断：本页无新增（公告全部早于收集时间范围）→ 终止翻页
        if new_count == 0:
            _log(f"\033[33m[采集] 站点「{name}」：本页公告均早于收集时间范围，触发时间熔断停止采集\033[0m")
            reached_max = False
            break
    if reached_max and page_depth > 1:
        _log(f"[采集] 站点「{name}」：到达最大翻页数（{page_depth}页）停止采集")
    stats["ok"] = sum(1 for it in items if "error" not in it)
    stats["fail"] = sum(1 for it in items if "error" in it)
    return items, stats


def parse_yfbzb(src, cutoff_dash: str, end_dash: str, max_pages: int = 150):
    """乙方宝（yfbzb.com）搜索源：按行业关键词搜索招标公告列表。
    - 每个关键词从第1页翻页，列表按时间倒序，出现早于截止日期即熔断；
    - 表格行解析：标题+详情链接 / 公告类型 / 地区 / 发布时间；
    - 请求使用 fetch_with_requests（浏览器头 + 限速 + 重试），不消耗 AI。"""
    import urllib.parse
    name = src.get("name", src["key"])
    words = src.get("search_words") or []
    page_size = int(src.get("parse", {}).get("page_size", 30) or 30)
    items = []
    for kw in words:
        before = len(items)
        base = ("https://www.yfbzb.com/search/invitedBidSearch?defaultSearch=true&keyword="
                + urllib.parse.quote(kw) + f"&pageNo=1&pageSize={page_size}")
        consec_empty = 0
        for page in range(1, max_pages + 1):
            url = base.replace("pageNo=1", f"pageNo={page}") if page > 1 else base
            try:
                html = fetch_with_requests(url)
            except Exception as exc:  # noqa: BLE001
                _log(f"\033[31m[采集] 站点「{name}」：关键词「{kw}」第{page}页请求失败：{exc}\033[0m")
                break
            soup = BeautifulSoup(html, "lxml")
            rows = soup.select("table tr")
            got = 0
            reached_cutoff = False
            for tr in rows:
                tds = tr.find_all("td")
                if len(tds) < 4:
                    continue
                a = tds[0].find("a")
                if not a:
                    continue
                title = a.get_text(strip=True)
                link = (a.get("href") or "").strip()
                if not title or not link:
                    continue
                d = _normalize_date(tds[3].get_text(strip=True))
                if not d:
                    continue
                if d < cutoff_dash:
                    reached_cutoff = True
                    break
                url = ("https://www.yfbzb.com" + link) if link.startswith("/") else ("https://www.yfbzb.com/" + link)
                items.append({
                    "title": title,
                    "url": url,
                    "date": d,
                    "stage": tds[1].get_text(strip=True) or src.get("stage", "公告"),
                    "province": _province_from_region(tds[2].get_text(strip=True)),
                    "region": tds[2].get_text(strip=True),
                })
                got += 1
            if reached_cutoff:
                _log(f"\033[33m[采集] 站点「{name}」：关键词「{kw}」翻到第{page}页出现早于截止日期，熔断\033[0m")
                break
            if got == 0:
                consec_empty += 1
                if consec_empty >= 2:
                    _log(f"[采集] 站点「{name}」：关键词「{kw}」连续{consec_empty}页无数据，停止")
                    break
            else:
                consec_empty = 0
        _log(f"[采集] 站点「{name}」：关键词「{kw}」新增 {len(items) - before} 条")
    return items


def parse_szwater_search(src, cutoff_dash: str, end_dash: str, max_pages: int = 10):
    """深圳环水集团·招标采购（szwater_zb）站内搜索源：
    - 列表页只显示最新公告，用户业务关键词项目（会议/LED屏/视频会议等）若发布时间稍早
      会被挤出列表前几页，导致漏抓；
    - 使用站内搜索 /search.jspx?q=关键词（倒序分页 search_{page}.jspx?q=...）按关键词深挖；
    - 每个关键词从第1页翻页，出现早于截止日期即熔断；
    - 请求使用 fetch_with_requests（浏览器头 + 限速 + 重试），不消耗 AI。"""
    import urllib.parse
    name = src.get("name", src["key"])
    words = src.get("search_words") or []
    base = "https://cg.sz-water.com.cn"
    items = []
    for kw in words:
        before = len(items)
        q = urllib.parse.quote(kw)
        consec_empty = 0
        for page in range(1, max_pages + 1):
            url = f"{base}/search.jspx?q={q}" if page == 1 else f"{base}/search_{page}.jspx?q={q}"
            try:
                html = fetch_with_requests(url)
            except Exception as exc:  # noqa: BLE001
                _log(f"\033[31m[采集] 站点「{name}」：关键词「{kw}」第{page}页请求失败：{exc}\033[0m")
                break
            soup = BeautifulSoup(html, "lxml")
            lis = soup.select("div.List1 ul li") or soup.select("div.List2 ul li")
            got = 0
            reached_cutoff = False
            for li in lis:
                a = li.find("a")
                if not a:
                    continue
                title = a.get_text(strip=True)
                link = (a.get("href") or "").strip()
                if not title or not link:
                    continue
                date_el = li.select_one("p span.Gray.Right") or li.select_one("p")
                d = _normalize_date(date_el.get_text(strip=True) if date_el else "")
                if not d:
                    continue
                if d < cutoff_dash:
                    reached_cutoff = True
                    break
                url = abs_url(base, link)
                items.append({
                    "title": title,
                    "url": url,
                    "date": d,
                    "stage": src.get("stage", "公告"),
                    "province": src.get("source_province", "") or "",
                })
                got += 1
            if reached_cutoff:
                _log(f"\033[33m[采集] 站点「{name}」：关键词「{kw}」翻到第{page}页出现早于截止日期，熔断\033[0m")
                break
            if got == 0:
                consec_empty += 1
                if consec_empty >= 2:
                    _log(f"[采集] 站点「{name}」：关键词「{kw}」连续{consec_empty}页无数据，停止")
                    break
            else:
                consec_empty = 0
        _log(f"[采集] 站点「{name}」：关键词「{kw}」新增 {len(items) - before} 条")
    return items


def parse_szu_datanews(src, cutoff_dash: str, end_dash: str):
    """深圳大学招投标管理中心（szu_bidding）源：
    - 列表页（第一页）内嵌全量公告 JSON（var datanews = [...]），kkpager 为前端分页；
    - 直接解析首屏 JSON，按发布时间倒序，早于截止日期即熔断；
    - 每条字段：showTitle=标题、date/showDate=日期、url.asString=链接（相对路径用列表页拼接）；
    - 支持 list_urls 配置多个栏目（招标公告/中标公示/采购意向公开等）。"""
    import json
    import re as _re
    name = src.get("name", src["key"])
    items = []
    list_urls = src.get("list_urls") or []
    if not list_urls and src.get("list_url"):
        list_urls = [src["list_url"]]
    for lu in list_urls:
        stage = lu.get("stage") or src.get("stage", "公告") if isinstance(lu, dict) else src.get("stage", "公告")
        url = lu.get("url") if isinstance(lu, dict) else lu
        try:
            html = fetch_with_requests(url)
        except Exception as exc:  # noqa: BLE001
            _log(f"\033[31m[采集] 站点「{name}」：{url} 请求失败：{exc}\033[0m")
            continue
        m = _re.search(r"var\s+datanews\s*=\s*(\[.*?\])\s*;", html, _re.S)
        if not m:
            _log(f"\033[31m[采集] 站点「{name}」：{url} 未找到 datanews JSON，跳过\033[0m")
            continue
        try:
            rows = json.loads(m.group(1))
        except Exception as exc:  # noqa: BLE001
            _log(f"\033[31m[采集] 站点「{name}」：{url} datanews JSON 解析失败：{exc}\033[0m")
            continue
        before = len(items)
        stale = 0
        for row in rows:
            title = (row.get("showTitle") or row.get("tipsTitle") or "").strip()
            if not title:
                continue
            d = _normalize_date(row.get("showDate") or row.get("date") or "")
            if not d:
                continue
            if d < cutoff_dash:
                # 置顶公告可能早于窗口且夹在最新数据中，先跳过；连续旧数据才熔断
                stale += 1
                if stale >= 30:
                    break
                continue
            stale = 0
            link = (row.get("url") or {}).get("asString") or ""
            full = abs_url(url, link)
            items.append({
                "title": title,
                "url": full,
                "date": d,
                "stage": stage,
                "province": src.get("source_province", "") or "",
            })
        _log(f"[采集] 站点「{name}」：{url} 解析 {len(items) - before} 条")

    # 深大详情页为静态页（bidding.szu.edu.cn/info/xxx.htm），并发抓正文存 item["detail"]，
    # 前端列表卡片直接展示，不点开也能看核心内容；外部 SPA（easyjcx 等）跳过。
    static_items = [it for it in items if "bidding.szu.edu.cn" in (it.get("url") or "")]
    if static_items:
        _log(f"\033[36m[详情] 站点「{name}」：对 {len(static_items)} 条静态详情页抓正文\033[0m")
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            futs = {ex.submit(_szu_fetch_detail_text, it.get("url", "")): it for it in static_items}
            for fut in concurrent.futures.as_completed(futs):
                it = futs[fut]
                try:
                    text = fut.result()
                except Exception:  # noqa: BLE001
                    continue
                if text:
                    it["detail"] = {"content": text[:6000]}
    return items


# ================= 招标要求（评标方式）与资质匹配（雅乐实业可投判断） =================
# 雅乐实业资质画像（用户确认）：
#   1. 电子与智能化工程专业承包二级
#   2. 安全生产许可证 + ISO 体系认证
#   3. 音视频、舞台灯光、舞台机械、音响专业能力
# 评标方式与资质要求只写在公告详情正文里，列表页没有。对招标/采购类公告抓正文后，
# 用纯规则（0 AI 成本）提取三项：
#   bid_method  评标/采购方式：竞价 / 最低价 / 综合评分 / ""
#   qual_text   资格要求原文片段（截断）
#   qual_ok     雅乐能否满足资格门槛：ok 可投 / risk 需核对 / no 不可投

_RE_JINGJIA = re.compile(r"竞价")
# 正文里的「竞价」需限定语境，避免"不得恶意竞价""竞价失败"等噪声误判
_RE_JINGJIA_STRICT = re.compile(r"竞价(?:采购|成交|方式|报价|系统|平台|公告|出让|交易)")
_RE_XUNJIA = re.compile(r"询价")
_RE_LOWEST = re.compile(
    r"最低(?:评标)?价(?:法)?|经评审的最低(?:投标)?价|最低投标价|最低报价(?:法|中标)|低价中标|比价")
_RE_SCORE = re.compile(r"综合(?:评分|评估|打分)(?:法)?")

# 雅乐达不到的资质门槛 → 不可投
_QUAL_NO_PATTERNS = [
    # 智能化/机电类高等级
    r"电子与智能化工程专业承包\s*[一壹]\s*级",
    r"电子与智能化工程专业承包\s*甲级",
    r"电子与智能化工程专业承包\s*特级",
    r"建筑智能化工程(?:专业承包|设计)?\s*(?:与施工)?\s*[一壹]\s*级",
    r"建筑机电安装工程专业承包\s*[一壹]\s*级",
    r"机电工程施工总承包",
    r"建筑(?:工程)?施工总承包",
    r"市政(?:公用)?工程施工总承包",
    r"电力工程施工总承包",
    r"通信工程施工总承包",
    r"消防设施工程专业承包",
    r"建筑装修装饰工程专业承包",
    r"涉密信息系统集成",
    r"信息系统集成及服务\s*[一壹]\s*级",
    r"音视频集成工程企业(?:能力|资质)\s*[一壹]\s*级",
    r"(?:舞台|演艺)设备(?:工程)?(?:设计|安装).{0,6}[一壹]\s*级",
    # 其他行业的专项资质（雅乐不持有，出现即门槛不符）
    r"医疗器械(?:经营|生产)(?:许可|备案)|医疗器械注册证",
    r"药品(?:经营|生产)许可",
    r"食品(?:经营|生产)许可",
    r"物业服务企业(?:资质|备案)|物业管理(?:企业)?资质",
    r"印刷经营许可",
    r"特种设备(?:安装|改造|维修|制造|生产)许可",
    r"电梯(?:安装|改造|维修|制造)许可",
    r"危险化学品(?:经营|生产)许可",
    r"保安服务许可",
    r"劳务派遣经营许可",
    r"道路运输经营许可",
    r"检验检测机构资质认定|\bCMA\b|\bCNAS\b",
    r"水利(?:水电)?工程施工总承包|公路工程施工总承包|铁路工程施工总承包|港口与航道",
    r"环保工程专业承包|环境污染治理",
    r"建筑幕墙|地基基础工程|钢结构工程专业承包|古建筑工程",
    r"输变电工程专业承包",
    r"工程设计(?:综合|行业|专业)资质|城乡规划编制|测绘资质",
    r"地质灾害|造林绿化|园林绿化(?:施工)?资质",
    r"锅炉(?:安装|制造)|压力管道(?:安装|设计)",
    r"消防设施维护保养检测",
    r"会计师事务所执业|律师事务所执业|拍卖经营许可|烟草专卖|粮食收购",
]
_RE_QUAL_NO = re.compile("|".join(_QUAL_NO_PATTERNS))

# 雅乐可能具备、但需人工核对（同级或未定级）→ 需核对
_QUAL_RISK_PATTERNS = [
    r"机电安装工程专业承包",
    r"电子与智能化工程专业承包\s*[二贰三叁]\s*级",
    r"建筑智能化工程(?:专业承包)?\s*[二贰三叁]\s*级",
    r"安全技术防范", r"安防(?:工程)?(?:资质|设计施工|系统)",
    r"音视频集成", r"信息系统集成",
    r"舞台(?:灯光|机械|音响)", r"专业音响",
    r"安全生产许可证",
]
_RE_QUAL_RISK = re.compile("|".join(_QUAL_RISK_PATTERNS))

# 资格要求段落定位（"二、申请人的资格要求：" / "投标人资格要求" / "供应商资格要求"）
_RE_QUAL_SECTION = re.compile(
    r"(?:申请人|投标人|供应商|报价人)(?:的)?(?:特定)?资格(?:要求|条件)\s*[:：]?\s*([\s\S]{0,1500})")
# 段落到下一个大标题截止，避免把整篇正文当资格要求
_RE_SECTION_END = re.compile(r"\n\s*[三四五六七八九十]、\s*\S")


def _extract_bid_method(title: str, text: str) -> str:
    """判断招标要求属于哪种价格竞争类型。返回：竞价 / 最低价 / 综合评分 / ""。
    标题信号最可靠（"竞价采购公告""询价公告"），正文作为补充。
    询价按行业惯例为最低价成交，归入「最低价」；竞争性谈判/磋商不归入（需方案比选）。"""
    t = title or ""
    if _RE_JINGJIA.search(t):
        return "竞价"
    if _RE_LOWEST.search(t):
        return "最低价"
    if _RE_XUNJIA.search(t):
        return "最低价"
    blob = text or ""
    if not blob:
        return ""
    if _RE_JINGJIA_STRICT.search(blob):
        return "竞价"
    if _RE_LOWEST.search(blob):
        return "最低价"
    if _RE_SCORE.search(blob):
        return "综合评分"
    return ""


def _extract_qual(title: str, text: str):
    """返回 (qual_text, qual_ok)。qual_ok: ok 可投 / risk 需核对 / no 不可投 / "" 无信息。

    判定依据优先用「资格要求」段落（公告里专门列门槛的地方，最准）；
    没有该段落时只在全文里定位资质相关上下文，命中不了明确要求就返回空（无信息），
    避免把"未提及资质"误判成"雅乐可投"。"""
    blob = text or ""
    section = ""
    m = _RE_QUAL_SECTION.search(blob)
    if m:
        section = m.group(1)
        end = _RE_SECTION_END.search(section)
        if end:
            section = section[:end.start()]
    section = section.strip()
    qual_text = re.sub(r"\s+", " ", section)[:400] if section else ""

    if section:
        scope = section
    else:
        # 无资格要求段落：只在全文里截取资质相关上下文，作为弱证据
        m2 = re.search(r"([\s\S]{0,120}(?:资格要求|资质要求|须具备|应具备)[\s\S]{0,700})", blob)
        if not m2:
            return qual_text, ""
        scope = m2.group(1)

    if _RE_QUAL_NO.search(scope):
        return qual_text, "no"
    if _RE_QUAL_RISK.search(scope):
        return qual_text, "risk"
    # 明确写了「特定资格要求：无」或只要求政府采购法 22 条通用条件 → 门槛低，可投
    if section:
        return qual_text, "ok"
    return qual_text, ""


def _ccgp_fetch_detail_text(url: str, limit: int = 8000) -> str:
    """抓中国政府采购网详情页正文（静态 HTML）。失败返回空串，不影响主流程。
    正文容器用「起始标签定位 + 平衡 div 计数」提取，避免非贪婪正则在内层 </div> 提前截断。"""
    import html as _html
    try:
        raw = fetch_with_requests(url, retries=2)
    except Exception:  # noqa: BLE001
        return ""
    if not raw:
        return ""
    raw = re.sub(r"<(script|style)[^>]*>[\s\S]*?</\1>", " ", raw, flags=re.I)

    def _pick_region(src):
        for pat in (r'class="[^"]*vF_detail_content[^"]*"', r'id="print-content"',
                    r'class="[^"]*vT_detail_content[^"]*"'):
            m = re.search(pat, src)
            if not m:
                continue
            start = src.rfind("<div", 0, m.start())
            if start < 0:
                start = m.start()
            depth = 0
            i = start
            while i < len(src):
                tag_start = src.find("<", i)
                if tag_start < 0:
                    break
                tag_end = src.find(">", tag_start)
                if tag_end < 0:
                    break
                tag = src[tag_start:tag_end + 1]
                if tag.startswith("<!--"):
                    i = src.find("-->", tag_end)
                    i = i + 3 if i > 0 else tag_end + 1
                    continue
                if tag.startswith("</div"):
                    depth -= 1
                    if depth <= 0:
                        return src[start:tag_end + 1]
                elif tag[:4].lower() == "<div":
                    depth += 1
                i = tag_end + 1
        return ""

    body = _pick_region(raw) or raw
    body = re.sub(r"<(?:br|/p|/div|/tr|/td|/h\d|/li)[^>]*>", "\n", body, flags=re.I)
    body = re.sub(r"<[^>]+>", " ", body)
    body = _html.unescape(body)
    body = re.sub(r"[ \t\u3000\u00a0]+", " ", body)
    body = re.sub(r"\n\s*\n+", "\n", body).strip()
    return body[:limit]


def enrich_bid_requirements(items, max_items: int = 1200, workers: int = 4, log=None):
    """对招标/采购类公告抓详情正文，规则提取评标方式与资质匹配，就地写入条目。
    只处理 ccgp 静态详情页（可稳定抓取）；已有 bid_method/qual_ok 的条目跳过，天然增量。
    max_items 控制单次耗时（约 1 秒/条 / workers）。"""
    _log = log or (lambda *a, **k: None)
    todo = [
        it for it in items
        if it.get("stage") == "招标"
        and "ccgp.gov.cn" in (it.get("url") or "")
        and not it.get("_qual_scanned")
    ]
    if not todo:
        _log("[规则] 招标要求/资质匹配：无待处理条目")
        return 0
    todo = todo[:max_items]
    _log(f"\033[36m[规则] 招标要求/资质匹配：对 {len(todo)} 条招标公告抓正文并提取（0 AI 成本）\033[0m")
    done = 0

    def _one(it):
        text = _ccgp_fetch_detail_text(it.get("url", ""))
        it["_qual_scanned"] = True
        if not text:
            return False
        method = _extract_bid_method(it.get("title", ""), text)
        qual_text, qual_ok = _extract_qual(it.get("title", ""), text)
        if method:
            it["bid_method"] = method
        if qual_ok:
            it["qual_ok"] = qual_ok
        if qual_text:
            it["qual_text"] = qual_text
        return True

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(_one, it) for it in todo]
        for i, fut in enumerate(concurrent.futures.as_completed(futs), 1):
            try:
                if fut.result():
                    done += 1
            except Exception:  # noqa: BLE001
                pass
            if i % 100 == 0:
                _log(f"[规则] 已处理 {i}/{len(todo)} 条，成功 {done} 条")
    _log(f"\033[32m[规则] 招标要求/资质匹配完成：{done}/{len(todo)} 条提取到正文\033[0m")
    return done


def _szu_fetch_detail_text(url: str, limit: int = 6000):
    """抓深圳大学招投标详情页正文（v_news_content / vsb_content 区域），失败返回空串。"""
    import re as _re
    try:
        html = fetch_with_requests(url)
    except Exception:  # noqa: BLE001
        return ""

    def _pick_region(html_src):
        # 优先匹配 v_news_content（正文容器），否则 vsb_content；
        # 用起始标签定位 + 平衡 div 计数，提取完整内容区，避免非贪婪截断。
        for pat in (r'class="[^"]*v_news_content[^"]*"', r'id="vsb_content"'):
            m = _re.search(pat, html_src)
            if not m:
                continue
            start = html_src.rfind("<div", 0, m.start())
            if start < 0:
                start = m.start()
            depth = 0
            i = start
            while i < len(html_src):
                tag_start = html_src.find("<", i)
                if tag_start < 0:
                    break
                tag_end = html_src.find(">", tag_start)
                if tag_end < 0:
                    break
                tag = html_src[tag_start:tag_end + 1]
                if tag.startswith("<!--"):
                    i = html_src.find("-->", tag_end)
                    i = i + 3 if i > 0 else tag_end + 1
                    continue
                if tag.startswith("</div"):
                    depth -= 1
                    if depth <= 0:
                        return html_src[start:tag_end + 1]
                elif tag.startswith("<div") or tag.startswith("<DIV"):
                    depth += 1
                i = tag_end + 1
        return ""
    region = _pick_region(html)
    if not region:
        return ""
    # 移除脚本/样式/内联样式，提取纯文本
    region = _re.sub(r"<script[\s\S]*?</script>", " ", region, flags=_re.I)
    region = _re.sub(r"<style[\s\S]*?</style>", " ", region, flags=_re.I)
    text = _re.sub(r"<[^>]+>", " ", region)
    text = _re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def _crcement_fetch_json(url: str, body: dict):
    """华润建材采购平台 API 抓取：站点 TLS 使用旧的 renegotiation 协议，
    需开启 OP_LEGACY_SERVER_CONNECT 才能建立连接；纯规则，0 AI 调用。"""
    import ssl as _ssl
    import json as _json
    ctx = _ssl.create_default_context()
    try:
        ctx.options |= _ssl.OP_LEGACY_SERVER_CONNECT
    except Exception:  # noqa: BLE001
        pass
    payload = _json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=payload, method="POST", headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0",
        "Content-Type": "application/json",
        "Referer": "https://b2b.crcement.com/",
        "Origin": "https://b2b.crcement.com",
    })
    with urllib.request.urlopen(req, timeout=15, context=ctx) as r:
        return _json.loads(r.read().decode("utf-8", errors="replace"))


def parse_crcement(src, cutoff_dash: str, end_dash: str):
    """华润建材科技·网上招采平台（crcement）API 源：
    - 公告列表接口 POST /srm-source/portal/souNotice/listPageBySou（公开，无需登录）；
    - tempCode：2=采购公告、3=投标邀请函、5=延长报价公告；
    - 响应 records 含 title / startDate / endDate / sourceNum / status / context（HTML 全文）；
    - 按发布时间倒序，早于截止日期即熔断；页面 URL 用 /home/notice-detail?id=xxx。"""
    name = src.get("name", src["key"])
    base = "https://b2b.crcement.com"
    api = base + "/srm-source/portal/souNotice/listPageBySou"
    temp_codes = src.get("temp_codes") or ["2", "3", "5"]
    items = []
    for tc in temp_codes:
        before = len(items)
        consec_empty = 0
        for page in range(1, 201):
            try:
                d = _crcement_fetch_json(api, {
                    "tempCode": tc, "pageNum": page, "pageSize": 50, "queryTotal": "0",
                })
            except Exception as exc:  # noqa: BLE001
                _log(f"\033[31m[采集] 站点「{name}」：tempCode={tc} 第{page}页请求失败：{exc}\033[0m")
                break
            recs = (d.get("data") or {}).get("records") or []
            got = 0
            reached_cutoff = False
            for r in recs:
                title = (r.get("title") or r.get("souName") or "").strip()
                if not title:
                    continue
                d0 = _normalize_date(r.get("startDate") or r.get("createTime") or "")
                if not d0:
                    continue
                if d0 < cutoff_dash:
                    reached_cutoff = True
                    break
                rid = r.get("id") or ""
                # 列表接口 records 已含 context（HTML 全文），清洗后存 item["detail"]，前端直接展示
                ctx = r.get("context") or r.get("souContent") or ""
                ctx_text = ""
                if ctx:
                    ctx_text = re.sub(r"<[^>]+>", " ", str(ctx))
                    ctx_text = re.sub(r"\s+", " ", ctx_text).strip()
                items.append({
                    "title": title,
                    "url": f"{base}/#/home/notice-detail?id={rid}" if rid else (r.get("sourceNum") or title),
                    "date": d0,
                    "stage": src.get("stage", "公告"),
                    "province": src.get("source_province", "") or "",
                    "source_num": r.get("sourceNum") or "",
                    "end_date": (r.get("endDate") or "")[:10],
                    "status": r.get("status") or "",
                    "detail": {"content": ctx_text[:6000]} if ctx_text else None,
                })
                got += 1
            if reached_cutoff:
                _log(f"\033[33m[采集] 站点「{name}」：tempCode={tc} 第{page}页出现早于截止日期，熔断\033[0m")
                break
            if got == 0:
                consec_empty += 1
                if consec_empty >= 2:
                    _log(f"[采集] 站点「{name}」：tempCode={tc} 连续{consec_empty}页无数据，停止")
                    break
            else:
                consec_empty = 0
            if page >= 200:
                _log(f"[采集] 站点「{name}」：tempCode={tc} 到达最大翻页数停止")
        _log(f"[采集] 站点「{name}」：tempCode={tc} 新增 {len(items) - before} 条")
    return items


# ============ 中交招商局电子招标采购平台（ciesco） ============
# 平台特点：
#  - 列表接口 POST /zsj-menhu-web/gonggao/pageQuery，受 WAF 概率性拦截（同 URL 有时 200 有时 403）；
#  - 请求必须带签名 header：X-Timestamp = Date.now()；
#    concat = str(now) + lastUrl(接口名) + templateConfig；chars = sorted(concat)[::-1]；
#    X-Authorization = md5(''.join(chars))；
#  - templateConfig 从门户模板配置 /portalDomain/getTemplateConfigByDomain 获取（templateConfig 字段）；
#  - gongGaoType：1=采购公告、2=评审结果(成交候选人公示)、3=项目结果、4=项目终止；
#  - 分页固定 15 条/页（pageSize 其他值返回空列表）；数据按公告时间倒序，早于截止日期即熔断；
#  - 不同 gongGaoType 的列表项字段不同：type1/3 用 ggStartTime+ggGuid；type2 用 gongShiStartTime+guid；
#    type4 用 orderTime+zhongZhiGuid；详情路由 zbggDetail(采购/结果)/jgggDetail(评审)/zzggDetail(终止)。
_CIESCO_BASE = "https://dzzb.ciesco.com.cn"
_CIESCO_API = _CIESCO_BASE + "/zsj-menhu-web/gonggao/pageQuery"
_CIESCO_DEFAULT_TC = "92d58439-e6aa-42ff-b06a-4d4379a4b36c-78"


def _ms_to_dash(ms):
    """毫秒时间戳 -> YYYY-MM-DD；非法输入返回空串。"""
    if not ms:
        return ""
    try:
        return datetime.fromtimestamp(int(ms) / 1000).strftime("%Y-%m-%d")
    except Exception:  # noqa: BLE001
        return ""


def _ciesco_fetch_json(body, template_config: str, retries: int = 6):
    """中交平台列表接口：带 WAF 签名（X-Timestamp + X-Authorization）+ Referer，403 概率拦截时重试。
    实测 WAF 对同 URL 概率性 403（约 45%），与请求频率关系不大，故重试等待取短值。"""
    url = _CIESCO_API
    last_url = url.split("?")[0].split("/")[-1]  # "pageQuery"
    last = None
    for _i in range(retries):
        try:
            now = int(time.time() * 1000)
            concat = str(now) + last_url + template_config
            chars = sorted(concat)[::-1]
            auth = hashlib.md5("".join(chars).encode()).hexdigest()
            payload = json.dumps(body).encode("utf-8")
            req = urllib.request.Request(url, data=payload, method="POST", headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0",
                "Content-Type": "application/json",
                "Referer": _CIESCO_BASE + "/zsj-portal/trade-infomation",
                "Origin": _CIESCO_BASE,
                "X-Timestamp": str(now),
                "X-Authorization": auth,
            })
            with urllib.request.urlopen(req, timeout=15) as r:
                return json.loads(r.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 403:  # WAF 概率拦截，短等待后重试
                time.sleep(0.8 + random.random() * 0.7)
                continue
            raise
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(0.5 + random.random() * 0.5)
    raise last


def _ciesco_parse_type(src, gt, cutoff_dash: str, name: str, max_pages: int, template_config: str):
    """单公告类型抓取：翻页 15 条/页，早于截止日期熔断；页级失败短等后重试一次再停；返回该类型 items。
    详情 URL 采用官网真实跳转格式 /trade-infomation/detail/purchase-notice（带完整参数），
    并把列表接口已有的字段（项目编号 xmBH、招标方式 zbFangShi、截止时间 jieZhiTime、招标人）随 item 入库，
    供前端列表卡片直接展示，不点开也能看到核心信息。"""
    items = []
    consec_empty = 0
    for page in range(1, max_pages + 1):
        body = {"pageNum": page, "pageSize": 15, "total": 0,
                "xinXiGuanLiType": "1", "jiTuanId": "", "zbFangShi": "",
                "xmLeiXing": "", "gongGaoType": str(gt), "needErJiDanWei": 0,
                "gongGaoPageConfigDtoList": []}
        try:
            d = _ciesco_fetch_json(body, template_config)
        except Exception as exc:  # noqa: BLE001
            # 单页 403 失败不立即熔断：可能遇临时风控，整体重试一次该页
            _log(f"\033[33m[采集] 站点「{name}」：gongGaoType={gt} 第{page}页请求失败（{exc}），3秒后重试整页\033[0m")
            time.sleep(3.0)
            try:
                d = _ciesco_fetch_json(body, template_config)
            except Exception as exc2:  # noqa: BLE001
                _log(f"\033[31m[采集] 站点「{name}」：gongGaoType={gt} 第{page}页重试仍失败：{exc2}，停止\033[0m")
                break
        lst = (d.get("data") or {}).get("list") or []
        got = 0
        reached_cutoff = False
        for r in lst:
            title = (r.get("ggName") or "").strip()
            if not title:
                continue
            ts = r.get("ggStartTime") or r.get("gongShiStartTime") or r.get("orderTime") or r.get("createOrUpdatetime") or 0
            d0 = _ms_to_dash(ts)
            if not d0:
                continue
            if d0 < cutoff_dash:
                reached_cutoff = True
                break
            gid = r.get("ggGuid") or r.get("guid") or r.get("zhongZhiGuid") or ""
            rtype = r.get("type") or ""
            # 官网真实跳转（D3egdFGG.js 列表项组件）：
            # /trade-infomation/detail/purchase-notice?zbFangShi=&xinXiLaiYuan=&banBenHao=&guid=&dataLeiXing=&xmBH=&bdBH=&noticeType=
            # xinXiLaiYuan 缺省时回退到 dataLeiXing；noticeType 即 gongGaoType
            zbfs = str(r.get("zbFangShi") or "")
            xly = str(r.get("xinXiLaiYuan") or r.get("dataLeiXing") or "")
            bbh = str(r.get("banBenHao") or "")
            dlx = str(r.get("dataLeiXing") or "")
            xmbh = str(r.get("xmBH") or "")
            bdbh = str(r.get("bdBH") or "")
            if gid:
                url = (f"{_CIESCO_BASE}/zsj-portal/trade-infomation/detail/purchase-notice"
                       f"?zbFangShi={zbfs}&xinXiLaiYuan={xly}&banBenHao={bbh}"
                       f"&guid={gid}&dataLeiXing={dlx}&xmBH={xmbh}&bdBH={bdbh}"
                       f"&noticeType={gt}")
            else:
                url = ""
            items.append({
                "title": title,
                "url": url,
                "date": d0,
                "stage": src.get("stage", "公告"),
                "province": match_province(title) or src.get("source_province", "") or "",
                "zbr_name": r.get("zbrName") or r.get("zbRName") or "",
                "gg_guid": gid,
                "end_date": _ms_to_dash(r.get("ggEndTime") or r.get("jieZhiTime")),
                "project_no": xmbh or bdbh,          # 项目编号/标段编号（前端直接展示）
                "zb_method": zbfs,                    # 招标方式编码（前端映射中文）
                "ciesco_type": rtype,                 # 列表类型：menhugglist/menhuhxrgslist/menhujggglist/menhuxmzzlist
                "ciesco_gt": str(gt),                 # 公告类型：1采购/2评审/3结果/4终止
                "_ciesco_meta": {                     # 详情接口所需参数（后续抓正文用）
                    "guid": gid, "xinXiLaiYuan": xly, "banBenHao": bbh,
                    "zbFangShi": zbfs, "dataLeiXing": dlx, "gongGaoType": str(gt),
                },
            })
            got += 1
        if reached_cutoff:
            _log(f"\033[33m[采集] 站点「{name}」：gongGaoType={gt} 第{page}页出现早于截止日期，熔断\033[0m")
            break
        if got == 0:
            consec_empty += 1
            if consec_empty >= 2:
                _log(f"[采集] 站点「{name}」：gongGaoType={gt} 连续{consec_empty}页无数据，停止")
                break
        else:
            consec_empty = 0
        if page >= max_pages:
            _log(f"[采集] 站点「{name}」：gongGaoType={gt} 到达最大翻页数停止")
        # 域内限速：WAF 概率拦截与频率关系不大，短间隔即可
        time.sleep(0.3 + random.random() * 0.4)
    return items


def parse_ciesco(src, cutoff_dash: str, end_dash: str):
    """中交招商局电子招标采购平台（ciesco）API 源：
    - 公开接口 + WAF 签名（X-Timestamp / X-Authorization），纯规则 0 AI 调用；
    - gongGaoType：1=采购公告、2=评审结果、3=项目结果、4=项目终止（配置 gonggao_types 可选）；
    - 分页固定 15 条/页，按公告时间倒序，早于截止日期即熔断（30 天窗口约 380 页/类型）；
    - 多类型并发抓取提速，域内限速 + 403 重试防 WAF 封禁。"""
    name = src.get("name", src["key"])
    gonggao_types = [str(g) for g in (src.get("gonggao_types") or ["1", "2", "3", "4"])]
    max_pages = int(src.get("max_pages") or 400)
    template_config = src.get("template_config") or _CIESCO_DEFAULT_TC
    all_items = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(3, len(gonggao_types))) as ex:
        futs = {ex.submit(_ciesco_parse_type, src, gt, cutoff_dash, name, max_pages, template_config): gt
                for gt in gonggao_types}
        for fut in concurrent.futures.as_completed(futs):
            gt = futs[fut]
            try:
                items = fut.result()
            except Exception as exc:  # noqa: BLE001
                _log(f"\033[31m[采集] 站点「{name}」：gongGaoType={gt} 解析异常：{exc}\033[0m")
                continue
            _log(f"[采集] 站点「{name}」：gongGaoType={gt} 新增 {len(items)} 条")
            all_items.extend(items)
    return all_items


# ============ 招商局详情正文抓取（nonTender 系列接口） ============
# 官网详情页是 Nuxt SPA：列表接口 pageQuery 不含正文；正文需再调详情接口。
# 已从 BMdNJq2K.js($portService) + 实测确认各公告类型的正文接口配对：
#   gongGaoType=1 采购公告 -> purchaseNotice/nonTenderDetail
#   gongGaoType=2 评审/候选 -> candidateNotice/nonTenderDetail
#   gongGaoType=3 项目结果  -> resultNotice/nonTenderDetailV3
#   gongGaoType=4 项目终止  -> exceptionNotice/nonTenderExceptionDetail
# 请求体: {"guid", "xinXiLaiYuan", "banBenHao", "zbFangShi", "dataLeiXing", "gongGaoType"}
# 签名与列表接口相同（X-Timestamp + X-Authorization = md5(sorted(str(now)+lastUrl+templateConfig)[::-1])）。
_CIESCO_DETAIL_APIS = {
    "1": ("/zsj-menhu-web/gonggao/purchaseNotice/nonTenderDetail",
          "/zsj-menhu-web/gonggao/purchaseNotice/tenderDetail"),
    "2": ("/zsj-menhu-web/gonggao/candidateNotice/nonTenderDetail",
          "/zsj-menhu-web/gonggao/candidateNotice/tenderDetail"),
    "3": ("/zsj-menhu-web/gonggao/resultNotice/nonTenderDetailV3",
          "/zsj-menhu-web/gonggao/resultNotice/tenderDetail"),
    "4": ("/zsj-menhu-web/gonggao/exceptionNotice/nonTenderExceptionDetail",
          "/zsj-menhu-web/gonggao/exceptionNotice/tenderExceptionDetail"),
}


def _ciesco_fetch_detail_json(path: str, body: dict, template_config: str, retries: int = 8):
    """招商局详情接口（带 WAF 签名）；403 概率拦截时较长等待重试（批量抓取需低频率）。"""
    url = _CIESCO_BASE + path
    last_url = path.split("/")[-1]
    last = None
    for _i in range(retries):
        try:
            now = int(time.time() * 1000)
            concat = str(now) + last_url + template_config
            chars = sorted(concat)[::-1]
            auth = hashlib.md5("".join(chars).encode()).hexdigest()
            payload = json.dumps(body).encode("utf-8")
            req = urllib.request.Request(url, data=payload, method="POST", headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0",
                "Content-Type": "application/json",
                "Referer": _CIESCO_BASE + "/zsj-portal/trade-infomation/detail/purchase-notice",
                "Origin": _CIESCO_BASE,
                "X-Timestamp": str(now),
                "X-Authorization": auth,
            })
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 403:
                time.sleep(1.5 + random.random() * 1.5)
                continue
            raise
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(0.8 + random.random() * 0.7)
    raise last


def _ciesco_detail_text(value, limit: int = 6000):
    """详情字段清洗：去空白/去 HTML 标签，截断超长文本。"""
    if not value:
        return ""
    text = re.sub(r"<[^>]+>", " ", str(value))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def _ciesco_fetch_detail_one(it, template_config: str = _CIESCO_DEFAULT_TC):
    """抓单条 ciesco 公告正文，写入 it["detail"]（纯规则，0 AI）。
    成功后移除 _ciesco_meta（避免冗余入库）。失败抛异常由调用方跳过。"""
    meta = it.get("_ciesco_meta") or {}
    gt = meta.get("gongGaoType") or it.get("ciesco_gt") or "1"
    apis = _CIESCO_DETAIL_APIS.get(gt, _CIESCO_DETAIL_APIS["1"])
    body = {
        "guid": meta.get("guid", ""),
        "xinXiLaiYuan": meta.get("xinXiLaiYuan", ""),
        "banBenHao": meta.get("banBenHao", ""),
        "zbFangShi": meta.get("zbFangShi", ""),
        "dataLeiXing": meta.get("dataLeiXing", ""),
        "gongGaoType": gt,
    }
    detail = None
    for api in apis:
        try:
            d = _ciesco_fetch_detail_json(api, body, template_config)
        except Exception as exc:  # noqa: BLE001
            _log(f"\033[33m[详情] 招商局 {it.get('title','')[:30]} 接口 {api} 请求失败：{exc}\033[0m")
            continue
        if d.get("success"):
            detail = d.get("data") or {}
            break
        # 接口不匹配（dataSource/dataType notMatch）换下一个候选接口
    if not detail:
        raise RuntimeError("所有详情接口均未返回数据")
    # 提取关键字段（按公告类型结构不同分别处理）
    try:
        if isinstance(detail, dict) and detail.get("zbgg"):
            # 招标类（zbFangShi=10 等 tenderDetail 接口返回 zbgg 结构）
            detail_out = _ciesco_extract_zbgg(detail, it)
        elif isinstance(detail, dict) and detail.get("bpBaoGao"):
            # 招标类候选公示（candidateNotice/tenderDetail 返回 bpBaoGao 结构）
            detail_out = _ciesco_extract_bp_baogao(detail, it)
        elif gt == "1":
            detail_out = _ciesco_extract_purchase(detail, it)
        elif gt == "2":
            detail_out = _ciesco_extract_candidate(detail, it)
        elif gt == "3":
            detail_out = _ciesco_extract_result(detail, it)
        else:
            detail_out = _ciesco_extract_exception(detail, it)
        # 有正文/联系方式等有效信息才算成功
        has_val = any(v for k, v in detail_out.items() if k not in ("content", "requirement") and v)
        if detail_out.get("content") or has_val:
            it["detail"] = detail_out
            it["_detail_ok"] = True
    finally:
        it.pop("_ciesco_meta", None)
    return it


def _ciesco_extract_zbgg(detail, it):
    """招标类详情（zbFangShi=10 等走 tenderDetail 接口）：data.zbgg 含公告正文。"""
    zb = detail.get("zbgg") or {}
    if not isinstance(zb, dict):
        zb = {}
    return {
        "project_name": (zb.get("ggName") or zb.get("gcName") or it.get("title") or ""),
        "project_no": (zb.get("gcBH") or zb.get("bdBH") or it.get("project_no") or ""),
        "method": (zb.get("zbFangShiText") or zb.get("caiGouTypeText") or ""),
        "buyer": (zb.get("zbrName") or it.get("zbr_name") or ""),
        "deadline": (zb.get("jieZhiTimeText") or zb.get("zuiZhongTouBiaoEndTimeText") or it.get("end_date") or ""),
        "start_time": (zb.get("faBuTimeText") or zb.get("kbTimeText") or ""),
        "contact": (zb.get("lianXiRen") or zb.get("daiLiLinkManName") or ""),
        "phone": (zb.get("lianXiDianHua") or zb.get("daiLiLinkMobile") or ""),
        "email": (zb.get("dianZiYouXiang") or ""),
        "content": _ciesco_detail_text(zb.get("gongShiContent") or zb.get("zbContent") or zb.get("gongGaoContent")),
        "requirement": "",
        "winner": (zb.get("zhongBiaoRenName") or zb.get("dbZhongBiaoJieGuoGuid") or ""),
    }


def _ciesco_extract_bp_baogao(detail, it):
    """招标类候选/评标结果公示（zbFangShi=10, gongGaoType=2）：data.bpBaoGao。"""
    bp = detail.get("bpBaoGao") or {}
    if not isinstance(bp, dict):
        bp = {}
    return {
        "project_name": (bp.get("pbBaoGaoName") or bp.get("bdName") or it.get("title") or ""),
        "project_no": (bp.get("bdBH") or it.get("project_no") or ""),
        "method": (bp.get("pbBanFaText") or ""),
        "buyer": (bp.get("zbrName") or it.get("zbr_name") or ""),
        "deadline": _ciesco_ms_text(bp.get("gongShiEndTime")) or bp.get("gongShiEndTimeText") or "",
        "start_time": _ciesco_ms_text(bp.get("gongShiStartTime")) or bp.get("gongShiStartTimeText") or "",
        "contact": "",
        "phone": "",
        "email": "",
        "content": _ciesco_detail_text(bp.get("gongShiContentZiDingYi") or bp.get("beiZhu") or bp.get("pbBaoGaoName")),
        "requirement": "",
        "winner": "",
    }


def _ciesco_ms_text(ms):
    import datetime
    try:
        ms = int(ms)
        return datetime.datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ""


def _ciesco_extract_purchase(detail, it):
    """采购公告（gongGaoType=1）：xiangMu.lsBaoJian[0] 含采购内容/资格要求。"""
    xm = detail.get("xiangMu") or {}
    if not isinstance(xm, dict):
        xm = {}
    baojian = None
    ls = xm.get("lsBaoJian")
    if isinstance(ls, list) and ls:
        baojian = ls[0]
    if not isinstance(baojian, dict):
        baojian = {}
    lv = xm.get("liXiangVO") or {}
    if not isinstance(lv, dict):
        lv = {}
    content = _ciesco_detail_text(baojian.get("caiGouContent") or xm.get("caiGouContent") or xm.get("content"))
    requirement = _ciesco_detail_text(baojian.get("gysZiGeYaoQiu") or xm.get("gysZiGeYaoQiu"), 4000)
    return {
        "project_name": (xm.get("xiangMuName") or lv.get("gcName") or it.get("title") or ""),
        "project_no": (lv.get("gcBH") or baojian.get("baoJianBianHao") or baojian.get("baoHao") or it.get("project_no") or ""),
        "method": (xm.get("caiGouTypeText") or baojian.get("pingShenFangFa") or ""),
        "buyer": (xm.get("caiGouRenName") or it.get("zbr_name") or ""),
        "deadline": (xm.get("zuiZhongGongGaoEndTimeText") or xm.get("gongGaoEndTimeText") or it.get("end_date") or ""),
        "start_time": xm.get("gongGaoStartTimeText") or "",
        "contact": (xm.get("yiYiLianXiRen") or xm.get("caiGouRenLinkMan") or ""),
        "phone": (xm.get("yiYiLianXiPhone") or xm.get("caiGouRenLinkPhone") or xm.get("caiGouRenLinkMobile") or ""),
        "email": (xm.get("yiYiLianXiEmail") or xm.get("caiGouRenLinkEmail") or ""),
        "content": content,
        "requirement": requirement,
    }


def _ciesco_extract_candidate(detail, it):
    """评审/成交候选人公示（gongGaoType=2）：jieGuo 含公示期/候选供应商。"""
    jg = detail.get("jieGuo") or {}
    if not isinstance(jg, dict):
        jg = {}
    xm = jg.get("xiangMu") or {}
    if not isinstance(xm, dict):
        xm = {}
    lv = xm.get("liXiangVO") or {}
    if not isinstance(lv, dict):
        lv = {}
    bj = jg.get("baoJian") or {}
    if not isinstance(bj, dict):
        bj = {}
    # 候选供应商列表
    cands = jg.get("lsGongYingShang") or []
    cand_text = ""
    if isinstance(cands, list) and cands:
        names = []
        for c in cands:
            if isinstance(c, dict):
                nm = c.get("gongYingShangName") or c.get("name") or c.get("supplierName") or ""
                px = c.get("paiMing") or c.get("paixu") or ""
                if nm:
                    names.append(f"{px} {nm}".strip())
            elif c:
                names.append(str(c))
        cand_text = "；".join(names)[:1000]
    return {
        "project_name": (jg.get("gongShiName") or lv.get("gcName") or it.get("title") or ""),
        "project_no": (lv.get("gcBH") or bj.get("baoJianBianHao") or it.get("project_no") or ""),
        "method": jg.get("caiGouTypeText") or "",
        "buyer": it.get("zbr_name") or "",
        "deadline": jg.get("gongShiEndTimeText") or "",
        "start_time": jg.get("gongShiStartTimeText") or "",
        "contact": "",
        "phone": "",
        "email": "",
        "content": (_ciesco_detail_text(jg.get("yiChangYuanYinContent") or jg.get("content"))
                    or (f"成交候选人：{cand_text}" if cand_text else "")),
        "requirement": "",
        "candidate": cand_text,
    }


def _ciesco_extract_result(detail, it):
    """项目结果公告（gongGaoType=3）：jieGuo 含成交人/联系人。"""
    jg = detail.get("jieGuo") or {}
    if not isinstance(jg, dict):
        jg = {}
    return {
        "project_name": (jg.get("gongGaoName") or jg.get("gcName") or it.get("title") or ""),
        "project_no": (jg.get("gcBH") or jg.get("baoJianBianHao") or it.get("project_no") or ""),
        "method": jg.get("caiGouTypeText") or "",
        "buyer": (jg.get("caiGouRenName") or it.get("zbr_name") or ""),
        "deadline": "",
        "start_time": "",
        "contact": (jg.get("linkManName") or jg.get("daiLiLinkManName") or ""),
        "phone": (jg.get("linkManMobile") or jg.get("daiLiLinkMobile") or ""),
        "email": "",
        "content": _ciesco_detail_text(jg.get("reason") or jg.get("chengJiaoNeiRong") or jg.get("content")),
        "requirement": "",
        "winner": jg.get("chengJiaoRenName") or "",
    }


def _ciesco_extract_exception(detail, it):
    """项目终止公告（gongGaoType=4）：xiangMuException 含终止原因/联系人。"""
    xe = detail.get("xiangMuException") or {}
    if not isinstance(xe, dict):
        xe = {}
    xm = xe.get("xiangMu") or {}
    if not isinstance(xm, dict):
        xm = {}
    lv = xm.get("liXiangVO") or {}
    if not isinstance(lv, dict):
        lv = {}
    return {
        "project_name": (xe.get("xiangMuName") or xe.get("baoJianName") or it.get("title") or ""),
        "project_no": (xe.get("xiangMuBianHao") or xe.get("baoJianBianHao") or lv.get("gcBH") or it.get("project_no") or ""),
        "method": xe.get("caiGouTypeText") or "",
        "buyer": xe.get("caiGouRenName") or it.get("zbr_name") or "",
        "deadline": "",
        "start_time": "",
        "contact": xe.get("caiGouRenLinkMan") or "",
        "phone": xe.get("caiGouRenLinkPhone") or "",
        "email": "",
        "content": _ciesco_detail_text(xe.get("exceptionDesc") or xe.get("content")),
        "requirement": "",
        "reason": xe.get("exceptionTypeText") or "",
    }


def _aes_decrypt_payload(data, key: str, iv: str, encoding: str = "base64"):
    """福建式响应解密：密文先按 encoding 解码，再 AES-128-CBC PKCS7 解密为 UTF-8 文本。"""
    try:
        from Crypto.Cipher import AES
        from Crypto.Util.Padding import unpad
    except Exception:  # noqa: BLE001
        try:
            from Cryptodome.Cipher import AES
            from Cryptodome.Util.Padding import unpad
        except Exception:  # noqa: BLE001
            return None
    raw = base64.b64decode(data) if encoding == "base64" else bytes.fromhex(data)
    cipher = AES.new(key.encode(), AES.MODE_CBC, iv.encode())
    return unpad(cipher.decrypt(raw), 16).decode("utf-8", errors="ignore")


def _parse_api_json_segmented(src, cutoff: str, end_date: str):
    """通用 JSON-API 源分段深挖版：按 api_seg_days 天一段（默认3天）逐段翻页，
    每段翻到段首日期或本页无新增即停；段级上限 api_seg_limit（默认1000），
    站点级上限 api_site_limit（默认20000）。
    解决高密度 API 源（如深圳阳光采购平台）只翻最新几页、靠前时段公告被挤出的漏采问题。
    配置：api_segmented=True 启用；api_date_begin_field/api_date_end_field 必配（段范围按此传参）。"""
    # 日期参数统一规范化为 dash(YYYY-MM-DD)，兼容 main 传入的 compact(YYYYMMDD) 或 dash
    def _dash(s):
        s = str(s or "").replace("-", "")
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}" if len(s) == 8 else str(s or "")
    cutoff = _dash(cutoff)
    end_date = _dash(end_date)
    parse = src.get("parse") or {}
    api_url = src.get("api_url") or parse.get("api_url") or src.get("list_url")
    params = dict(src.get("api_params", {}) or parse.get("api_params", {}) or {})
    size = int(src.get("api_page_size", parse.get("api_page_size", 50)) or 50)
    title_f = src.get("title_field", parse.get("title_field", "title"))
    date_f = src.get("date_field", parse.get("date_field", "releaseTime"))
    link_f = src.get("link_field", parse.get("link_field", "linkTo"))
    prefix = src.get("link_prefix", "") or parse.get("link_prefix", "") or ""
    link_tpl = src.get("link_template", "") or parse.get("link_template", "") or ""
    stage = src.get("stage", "公告")
    list_field = src.get("api_list_field", "") or parse.get("api_list_field", "") or ""
    page_field = src.get("api_page_field", "") or parse.get("api_page_field", "") or "page"
    size_field = src.get("api_size_field", "") or parse.get("api_size_field", "") or "size"
    page_start = int(src.get("api_page_start", parse.get("api_page_start", 0)) or 0)
    page_calc = src.get("api_page_calc", "") or parse.get("api_page_calc", "") or ""
    form_mode = bool(src.get("api_form") or parse.get("api_form") or False)
    referer = src.get("api_referer", "") or parse.get("api_referer", "") or ""
    sign_key = src.get("api_sign_key", "") or parse.get("api_sign_key", "") or ""
    decrypt_cfg = src.get("api_decrypt", {}) or parse.get("api_decrypt", {}) or {}
    max_pages = int(src.get("api_max_pages", parse.get("api_max_pages", 120)) or 1)
    seg_days = int(src.get("api_seg_days", parse.get("api_seg_days", 3)) or 3)
    seg_limit = int(src.get("api_seg_limit", parse.get("api_seg_limit", 1000)) or 1000)
    site_limit = int(src.get("api_site_limit", parse.get("api_site_limit", 20000)) or 20000)
    name = src.get("name", src.get("key", "?"))
    items = []
    consec_fail = 0
    # 按段构建段列表（从最新往早）
    segments = []
    seg_end = end_date
    seg_begin = (datetime.strptime(end_date, "%Y-%m-%d") - timedelta(days=seg_days - 1)).strftime("%Y-%m-%d")
    while seg_begin >= cutoff:
        segments.append((seg_begin, seg_end))
        seg_end = (datetime.strptime(seg_begin, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
        seg_begin = (datetime.strptime(seg_begin, "%Y-%m-%d") - timedelta(days=seg_days)).strftime("%Y-%m-%d")
    if seg_begin < cutoff:
        last = (datetime.strptime(seg_end, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
        if last >= cutoff:
            segments.append((cutoff, last))
    for seg_begin, seg_end in segments:
        seg_seen = set()
        seg_items = 0
        reached_max = True
        page = page_start
        while page < page_start + max_pages:
            if seg_items >= seg_limit:
                _log(f"\033[33m[采集] 站点「{name}」段[{seg_begin}~{seg_end}]：本段达到{seg_limit}条上限，继续下一段\033[0m")
                break
            if len(items) >= site_limit:
                _log(f"\033[33m[采集] 站点「{name}」：到达单站点上限{site_limit}条，停止采集\033[0m")
                return items
            body = dict(params)
            page_val = page * size if page_calc == "multiply" else page
            body.update({page_field: page_val, size_field: size})
            if src.get("api_date_begin_field"):
                body[src["api_date_begin_field"]] = seg_begin
            if src.get("api_date_end_field"):
                # 排他上限：传次日覆盖段末全天
                seg_end_next = (datetime.strptime(seg_end, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
                body[src["api_date_end_field"]] = seg_end_next
            try:
                data = fetch_api_json(api_url, body, form=form_mode, referer=referer, sign_key=sign_key)
            except Exception as exc:  # noqa: BLE001
                consec_fail += 1
                _log(f"\033[31m[采集] 站点「{name}」段[{seg_begin}~{seg_end}]第{page}页请求失败（连续 {consec_fail}/3）：{exc}\033[0m")
                if consec_fail >= 3:
                    _log(f"\033[31m[采集] 站点「{name}」：连续3次请求失败，跳过该站点\033[0m")
                    return items
                break
            consec_fail = 0
            # 响应解密（福建式）
            if decrypt_cfg and isinstance(data, dict):
                enc = data.get("Data") or data.get("data") or ""
                dec = _aes_decrypt_payload(enc, decrypt_cfg.get("key", ""), decrypt_cfg.get("iv", ""),
                                           decrypt_cfg.get("encoding", "base64"))
                if dec:
                    try:
                        data = json.loads(dec)
                    except Exception:  # noqa: BLE001
                        data = None
                else:
                    data = None
            if data is None:
                reached_max = False
                break
            content = data
            if list_field:
                for part in list_field.split("."):
                    if isinstance(content, str):
                        try:
                            content = json.loads(content)
                        except Exception:  # noqa: BLE001
                            content = None
                            break
                    if isinstance(content, dict) and part in content:
                        content = content[part]
                    else:
                        content = None
                        break
                if not isinstance(content, list):
                    content = data
                    for key in ("content", "list", "rows", "items", "data", "records"):
                        if isinstance(content, dict) and key in content:
                            content = content[key]
                            if isinstance(content, str):
                                try:
                                    content = json.loads(content)
                                except Exception:  # noqa: BLE001
                                    content = None
                                    break
            else:
                for key in ("content", "list", "rows", "items", "data", "records"):
                    if isinstance(content, dict) and key in content:
                        content = content[key]
            if isinstance(content, dict) and isinstance(content.get("content"), list):
                content = content["content"]
            if isinstance(content, dict) and isinstance(content.get("list"), list):
                content = content["list"]
            if not isinstance(content, list) or not content:
                reached_max = False
                break
            page_start_len = len(items)
            page_new = 0
            for it in content:
                if not isinstance(it, dict):
                    continue
                title = str(it.get(title_f) or "").strip()
                if not title:
                    continue
                date = str(it.get(date_f) or "")[:10]
                if src.get("api_date_field_ms") or parse.get("api_date_field_ms"):
                    try:
                        ms = int(it.get(date_f) or 0)
                        date = (datetime.fromtimestamp(ms / 1000)).strftime("%Y-%m-%d")
                    except Exception:  # noqa: BLE001
                        date = str(it.get(date_f) or "")[:10]
                if date and date.replace("-", "") < cutoff.replace("-", ""):
                    continue
                key = (title, date)
                if key in seg_seen:
                    continue
                seg_seen.add(key)
                page_new += 1
                href = str(it.get(link_f) or "")
                if link_tpl and not href:
                    try:
                        d = dict(it)
                        tcode = str(it.get("noticeTypeCode") or "")
                        d["code"] = tcode.split("_")[-1] if "_" in tcode else ""
                        href = link_tpl.format(**d)
                    except Exception:  # noqa: BLE001
                        href = ""
                href = abs_url(api_url, href, prefix)
                items.append({"title": title, "url": href, "date": date, "stage": stage})
                seg_items += 1
            _log(f"[采集] 站点「{name}」段[{seg_begin}~{seg_end}]：第{page}页 | 本页解析 {page_new} 条")
            if page_new == 0:
                _log(f"\033[33m[采集] 站点「{name}」段[{seg_begin}~{seg_end}]：本页无新增，触发时间熔断\033[0m")
                reached_max = False
                break
            first_date = ""
            if isinstance(content[0], dict):
                first_date = str(content[0].get(date_f) or "")[:10]
                if src.get("api_date_field_ms") or parse.get("api_date_field_ms"):
                    try:
                        ms = int(content[0].get(date_f) or 0)
                        first_date = (datetime.fromtimestamp(ms / 1000)).strftime("%Y-%m-%d")
                    except Exception:  # noqa: BLE001
                        first_date = str(content[0].get(date_f) or "")[:10]
            if first_date and first_date.replace("-", "") < seg_begin.replace("-", ""):
                _log(f"\033[33m[采集] 站点「{name}」段[{seg_begin}~{seg_end}]：本页公告早于段起始，触发时间熔断\033[0m")
                reached_max = False
                break
            if len(content) < size:
                _log(f"[采集] 站点「{name}」段[{seg_begin}~{seg_end}]：接口已返回全部数据，停止采集")
                reached_max = False
                break
            page += 1
            time.sleep(0.2 + random.random() * 0.3)
        if reached_max and max_pages > 1:
            _log(f"[采集] 站点「{name}」段[{seg_begin}~{seg_end}]：到达最大翻页数（{max_pages}页）停止采集")
    return items


def _parse_api_json_custom(src, cutoff: str, end_date: str):
    """通用 JSON-API 源：POST JSON 请求，配置 api_params / api_page_size / 字段映射。
    兼容两种配置位置：顶层（旧）或 src.parse 内（admin 自助表单写入的 v2 结构）。
    扩展能力（webBuilder/esinteligentsearch 系列）：
      - api_form=True：以 form-urlencoded 提交（河南 getPageInfoListNewYzm）
      - api_list_field：点分路径定位列表字段（如 custom.infodata / result.records），
        中途遇到 JSON 字符串自动解析（陕西 esinteligentsearch content 为内层字符串）
      - api_page_field / api_size_field：自定义分页参数名（默认 page/size）
      - api_referer：自定义 Referer 头
      - api_sign_key：福建式 MD5 签名（portal-sign）
      - api_decrypt：响应 Data 字段 AES-CBC 解密，{key, iv, encoding}
      - api_page_start：起始页码（部分接口从 1 开始，如福建 PageNo）"""
    # 高密度源分段深挖：配置 api_segmented=True 时走分段版，逐段往前收全，不漏靠前公告
    if src.get("api_segmented") or (src.get("parse") or {}).get("api_segmented"):
        return _parse_api_json_segmented(src, cutoff, end_date)
    parse = src.get("parse") or {}
    api_url = src.get("api_url") or parse.get("api_url") or src.get("list_url")
    params = dict(src.get("api_params", {}) or parse.get("api_params", {}) or {})
    size = int(src.get("api_page_size", parse.get("api_page_size", 50)) or 50)
    title_f = src.get("title_field", parse.get("title_field", "title"))
    date_f = src.get("date_field", parse.get("date_field", "releaseTime"))
    link_f = src.get("link_field", parse.get("link_field", "linkTo"))
    prefix = src.get("link_prefix", "") or parse.get("link_prefix", "") or ""
    link_tpl = src.get("link_template", "") or parse.get("link_template", "") or ""
    stage = src.get("stage", "公告")
    list_field = src.get("api_list_field", "") or parse.get("api_list_field", "") or ""
    page_field = src.get("api_page_field", "") or parse.get("api_page_field", "") or "page"
    size_field = src.get("api_size_field", "") or parse.get("api_size_field", "") or "size"
    page_start = int(src.get("api_page_start", parse.get("api_page_start", 0)) or 0)
    page_calc = src.get("api_page_calc", "") or parse.get("api_page_calc", "") or ""
    time_field_name = src.get("api_time_field_name", "") or parse.get("api_time_field_name", "") or "infodate"
    form_mode = bool(src.get("api_form") or parse.get("api_form") or False)
    referer = src.get("api_referer", "") or parse.get("api_referer", "") or ""
    sign_key = src.get("api_sign_key", "") or parse.get("api_sign_key", "") or ""
    decrypt_cfg = src.get("api_decrypt", {}) or parse.get("api_decrypt", {}) or {}
    items = []
    max_pages = int(src.get("api_max_pages", parse.get("api_max_pages", 5)) or 1)  # 0 → 仅采集第一页
    name = src.get("name", src.get("key", "?"))
    consec_fail = 0
    reached_max = True
    for page in range(page_start, page_start + max_pages):
        if len(items) >= 800:
            _log(f"\033[33m[采集] 站点「{name}」：到达单站点上限800条，停止采集\033[0m")
            break
        body = dict(params)
        page_val = page * size if page_calc == "multiply" else page
        body.update({page_field: page_val, size_field: size})
        date_time = bool(src.get("api_date_field_time") or parse.get("api_date_field_time") or False)
        # 日期参数规范化：兼容 compact(YYYYMMDD) 与 dash(YYYY-MM-DD) 两种传入格式
        cutoff_c = str(cutoff or "").replace("-", "")
        end_c = str(end_date or "").replace("-", "")
        if src.get("api_date_begin_field"):
            b = f"{cutoff_c[:4]}-{cutoff_c[4:6]}-{cutoff_c[6:8]}"
            body[src["api_date_begin_field"]] = b + (" 00:00:00" if date_time else "")
        if src.get("api_date_end_field"):
            e = f"{end_c[:4]}-{end_c[4:6]}-{end_c[6:8]}"
            body[src["api_date_end_field"]] = e + (" 23:59:59" if date_time else "")
        if src.get("api_time_field"):
            tf_start = f"{cutoff_c[:4]}-{cutoff_c[4:6]}-{cutoff_c[6:8]} 00:00:00"
            tf_end = f"{end_c[:4]}-{end_c[4:6]}-{end_c[6:8]} 23:59:59"
            body[src["api_time_field"]] = [{"fieldName": time_field_name,
                                            "startTime": tf_start,
                                            "endTime": tf_end}]
        try:
            data = fetch_api_json(api_url, body, form=form_mode, referer=referer, sign_key=sign_key)
        except Exception as exc:  # noqa: BLE001
            consec_fail += 1
            _log(f"\033[31m[采集] 站点「{name}」：第{page}页请求失败（连续 {consec_fail}/3）：{exc}\033[0m")
            if consec_fail >= 3:
                _log(f"\033[31m[采集] 站点「{name}」：连续3次请求失败，跳过该站点\033[0m")
                break
            continue
        consec_fail = 0
        # 响应解密（福建式：Data 字段 base64+AES 后为 JSON 字符串）
        if decrypt_cfg and isinstance(data, dict):
            enc = data.get("Data") or data.get("data") or ""
            dec = _aes_decrypt_payload(enc, decrypt_cfg.get("key", ""), decrypt_cfg.get("iv", ""),
                                       decrypt_cfg.get("encoding", "base64"))
            if dec:
                try:
                    data = json.loads(dec)
                except Exception:  # noqa: BLE001
                    data = None
            else:
                data = None
        if data is None:
            reached_max = False
            break
        # 定位列表字段
        content = data
        if list_field:
            for part in list_field.split("."):
                if isinstance(content, str):
                    try:
                        content = json.loads(content)
                    except Exception:  # noqa: BLE001
                        content = None
                        break
                if isinstance(content, dict) and part in content:
                    content = content[part]
                else:
                    content = None
                    break
            if not isinstance(content, list):
                content = data
                for key in ("content", "list", "rows", "items", "data", "records"):
                    if isinstance(content, dict) and key in content:
                        content = content[key]
                        if isinstance(content, str):
                            try:
                                content = json.loads(content)
                            except Exception:  # noqa: BLE001
                                content = None
                                break
        else:
            for key in ("content", "list", "rows", "items", "data", "records"):
                if isinstance(content, dict) and key in content:
                    content = content[key]
        if isinstance(content, dict) and isinstance(content.get("content"), list):
            content = content["content"]
        if isinstance(content, dict) and isinstance(content.get("list"), list):
            content = content["list"]
        if not isinstance(content, list) or not content:
            reached_max = False
            break
        page_start_len = len(items)
        for it in content:
            if not isinstance(it, dict):
                continue
            title = str(it.get(title_f) or "").strip()
            if not title:
                continue
            date = str(it.get(date_f) or "")[:10]
            if src.get("api_date_field_ms") or parse.get("api_date_field_ms"):
                try:
                    ms = int(it.get(date_f) or 0)
                    date = (datetime.fromtimestamp(ms / 1000)).strftime("%Y-%m-%d")
                except Exception:  # noqa: BLE001
                    date = str(it.get(date_f) or "")[:10]
            href = str(it.get(link_f) or "")
            if link_tpl and not href:
                try:
                    d = dict(it)
                    tcode = str(it.get("noticeTypeCode") or "")
                    d["code"] = tcode.split("_")[-1] if "_" in tcode else ""
                    href = link_tpl.format(**d)
                except Exception:  # noqa: BLE001
                    href = ""
            href = abs_url(api_url, href, prefix)
            items.append({"title": title, "url": href, "date": date, "stage": stage})
        new_count = len(items) - page_start_len
        _log(f"[采集] 站点「{name}」：第{page}页 | 本页解析 {new_count} 条")
        # 时间熔断：本页第一条公告日期早于收集时间范围 → 终止翻页
        first_date = ""
        if isinstance(content[0], dict):
            first_date = str(content[0].get(date_f) or "")[:10]
            if src.get("api_date_field_ms") or parse.get("api_date_field_ms"):
                try:
                    ms = int(content[0].get(date_f) or 0)
                    first_date = (datetime.fromtimestamp(ms / 1000)).strftime("%Y-%m-%d")
                except Exception:  # noqa: BLE001
                    first_date = str(content[0].get(date_f) or "")[:10]
        if first_date and first_date.replace("-", "") < cutoff:
            _log(f"\033[33m[采集] 站点「{name}」：本页第一条公告日期早于收集时间范围，触发时间熔断停止采集\033[0m")
            reached_max = False
            break
        if len(content) < size:
            _log(f"[采集] 站点「{name}」：接口已返回全部数据，停止采集")
            reached_max = False
            break
    if reached_max and max_pages > 1:
        _log(f"[采集] 站点「{name}」：到达最大翻页数（{max_pages}页）停止采集")
    return items


def _parse_css(html, parse, link_prefix, default_stage, cutoff, list_url=""):
    soup = BeautifulSoup(html, "lxml")
    item_sel = parse.get("item", "")
    nodes = soup.select(item_sel) if item_sel else soup.find_all(["li", "tr", "div"])
    out = []
    t_sel, d_sel, l_sel = parse.get("title", ""), parse.get("date", ""), parse.get("link", "")
    for node in nodes:
        t = node.select_one(t_sel) if t_sel else None
        if t is None:
            t = node.find("a")
        if t is None:
            continue
        title = t.get_text(strip=True)
        if not title or "{{" in title:
            continue
        d_node = node.select_one(d_sel) if d_sel else None
        d = d_node.get_text(strip=True) if d_node else node.get_text(" ", strip=True)
        date = _normalize_date(d)
        if date and date.replace("-", "") < cutoff:
            continue
        a = node.select_one(l_sel) if l_sel else t
        if a is None and l_sel and getattr(node, "name", "") == l_sel:
            a = node
        href = (a.get("href") or "") if a else ""
        href = abs_url(list_url, href, link_prefix)
        out.append({"title": title, "url": href, "date": date or "", "stage": default_stage})
    return out


def _parse_regex(html, parse, link_prefix, default_stage, cutoff, list_url=""):
    out = []
    pattern = parse.get("pattern", "") or ""
    if pattern:
        # 单 pattern + 命名组 (?P<title>...) (?P<date>...) (?P<link>...)
        rx = re.compile(pattern, re.S)
        for m in rx.finditer(html):
            title = (m.group("title") if "title" in m.re.groupindex else m.group(0) or "").strip()
            if not title:
                continue
            d = ""
            if "date" in m.re.groupindex:
                d = _normalize_date(m.group("date"))
            if d and d.replace("-", "") < cutoff:
                continue
            href = (m.group("link") if "link" in m.re.groupindex else "") or ""
            href = abs_url(list_url, href, link_prefix)
            out.append({"title": title, "url": href, "date": d, "stage": default_stage})
        return out
    # 旧式：三个独立正则 title/date/link
    title_re = re.compile(parse.get("title", ""), re.S)
    date_re = re.compile(parse.get("date", ""), re.S)
    link_re = re.compile(parse.get("link", ""), re.S)
    for m in title_re.finditer(html):
        title = m.group("t").strip()
        d = ""
        dm = date_re.search(html, m.start(), m.end() + 400)
        if dm:
            d = _normalize_date(dm.group("d"))
        if d and d.replace("-", "") < cutoff:
            continue
        href = ""
        lm = link_re.search(html, m.start(), m.end() + 400)
        if lm:
            href = lm.group("u")
        href = abs_url(list_url, href, link_prefix)
        out.append({"title": title, "url": href, "date": d, "stage": default_stage})
    return out


def _normalize_date(text):
    # 支持四位年份（2026-10-14）与两位年份（26-10-14，自动补 20xx）
    raw = (text or "").strip()
    m = re.search(r"(\d{4}|\d{2})[-/年.](\d{1,2})[-/月.](\d{1,2})", raw)
    if m:
        y, mo, da = m.groups()
        if len(y) == 2:
            y = "20" + y
        return f"{y}-{int(mo):02d}-{int(da):02d}"
    # 兼容无年份的「月-日」格式（如新疆公共资源交易网的 12-21）：
    # 仅当整段文本就是 MM-DD / M-D 时按当前年份补齐；若补齐后晚于今天，则视为去年。
    m2 = re.fullmatch(r"(\d{1,2})[-/月](\d{1,2})日?", raw)
    if m2:
        mo, da = int(m2.group(1)), int(m2.group(2))
        if not (1 <= mo <= 12 and 1 <= da <= 31):
            return ""
        now = datetime.now()
        try:
            dt = datetime(now.year, mo, da)
        except ValueError:
            return ""
        if dt.date() > (now + timedelta(days=1)).date():
            try:
                dt = datetime(now.year - 1, mo, da)
            except ValueError:
                return ""
        return dt.strftime("%Y-%m-%d")
    return ""


def match_province(title: str):
    for prov, cities in PROVINCES.items():
        for token in cities:
            if token in title:
                return prov
    return None


def _province_from_region(region: str):
    """乙方宝列表的地区列（如 南京建邺区 / 广东茂名 / 全国）映射为省份。"""
    region = (region or "").strip()
    if not region or region in ("全国", "跨省", "其他", "-"):
        return ""
    for prov in PROVINCES:
        if region.startswith(prov):
            return prov
    for prov, cities in PROVINCES.items():
        for city in cities:
            if region.startswith(city):
                return prov
    return ""


def match_stage(title: str, rules=None):
    """按标题判断公告阶段（规划/招标/中标/更正/其他）。规则按优先级：更正 > 中标 > 规划 > 招标。"""
    for stage, words in (rules or STAGE_RULES):
        for w in words:
            if w in title:
                return stage
    return "其他"


def _months_ago_dash(dt, n):
    """返回 n 个自然月前的日期（YYYY-MM-DD）。"""
    y, m = dt.year, dt.month - n
    while m <= 0:
        y -= 1
        m += 12
    return f"{y:04d}-{m:02d}-{dt.day:02d}"


def _keep_result(it, cutoff):
    """已出最终结果的中标/成交公告（中标结果/成交结果/中标公告/成交公告等）仅保留近 3 个月；
    中标候选人/评标结果公示等未出最终结果的仍长期收录。规划/招标/更正（含废标/流标）不限。"""
    if it.get("stage") != "中标":
        return True
    d = it.get("date") or ""
    if d >= cutoff:
        return True
    t = it.get("title") or ""
    if any(w in t for w in ("候选人", "公示", "预中标", "预成交", "拟中标", "拟成交", "评标结果")):
        return True
    return False


def match_keywords(title: str, keywords=None):
    """按关键词组匹配，返回命中词列表；同义词组内任一词命中即收录。"""
    hits = []
    for group in (keywords or []):
        words = group.get("words", []) or []
        for w in words:
            if w and w in title and w not in hits:
                hits.append(w)
                break  # 每组只记一个代表词
    return hits


# 正文匹配上限：标题未命中关键词时，抓详情页正文做兜底匹配（每源最多 X 条、全局最多 Y 条），
# 避免 30 天全量窗口下请求量爆炸；正文仍无关键词的公告一律丢弃。
PER_SOURCE_CONTENT_LIMIT = 40
GLOBAL_CONTENT_LIMIT = 500


# 正文匹配黑名单：这些词在公告正文中过于常见（会议/视频/音频/显示/数字化等可出现在任何项目正文），
# 仅靠它们命中会误收无关项目（如农田/土地/物业/公路/政务新闻），因此正文兜底匹配时跳过；
# 标题匹配不受影响（标题含"会议系统/视频监控/数字化平台"等项目名仍正常收录）。
CONTENT_BLOCK_WORDS = {"会议", "视频", "音频", "显示", "数字化"}


def _match_content(url: str, keywords=None):
    """抓详情页正文，判断是否命中关键词（标题未中时的正文兜底匹配）。
    只返回命中词列表；抓取失败或正文无关键词返回 []，由调用方决定丢弃。
    宽泛词（CONTENT_BLOCK_WORDS）在正文中不作为命中依据，避免误收无关项目。"""
    if not url or not str(url).startswith("http"):
        return []
    try:
        html = fetch_with_requests(url, retries=2)
        # 剥掉脚本/样式/头部与标签，得到可检索纯文本
        text = re.sub(r"(?is)<(script|style|head).*?>.*?</\1>", " ", html)
        text = re.sub(r"(?s)<[^>]+>", " ", text)
        text = re.sub(r"\s+", " ", text)
        hits = []
        for group in (keywords or []):
            words = group.get("words", []) or []
            for w in words:
                if w in CONTENT_BLOCK_WORDS:
                    continue
                if w and w in text and w not in hits:
                    hits.append(w)
                    break
        return hits
    except Exception:  # noqa: BLE001
        return []


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=None, help="回溯天数（覆盖配置，默认读配置）")
    ap.add_argument("--out-dir", default=None, help="输出目录（默认脚本上级目录）")
    ap.add_argument("--only", default=None, help="只抓指定源（逗号分隔 key）")
    ap.add_argument("--no-ciesco-detail", action="store_true",
                    help="跳过 ciesco 详情正文补充（保留 _ciesco_meta 供后续独立脚本补抓）")
    ap.add_argument("--no-history", action="store_true",
                    help="重建模式：不合并历史 data.json，仅输出本次抓取+关键词过滤结果（用于清理历史无关数据）")
    ap.add_argument("--no-detail-enrich", action="store_true",
                    help="跳过招标要求/资质匹配的详情抓取（评标方式、资质可投判断）")
    ap.add_argument("--enrich-max", type=int, default=1200,
                    help="单次最多处理的招标公告条数（默认 1200，约 5 分钟）")
    args = ap.parse_args()

    script_dir = os.path.dirname(os.path.abspath(__file__))
    root = args.out_dir or os.path.dirname(script_dir)
    data_dir = os.path.join(root, "data")
    os.makedirs(data_dir, exist_ok=True)

    # 全局配置（settings + keywords + custom sources）
    pull_custom_config(root)
    settings, keywords, custom_sources = load_board_config(root)

    days = args.days if args.days else int(settings.get("date_range_days", 7) or 7)
    stages_selected = settings.get("stages") or []
    today = datetime.now()
    cutoff_date = today - timedelta(days=days)
    cutoff = cutoff_date.strftime("%Y%m%d")
    cutoff_dash = cutoff_date.strftime("%Y-%m-%d")
    end_dash = today.strftime("%Y-%m-%d")
    # 已出结果的中标/成交公告仅保留近 3 个自然月（结果类情报价值随时间衰减）
    result_cutoff_dash = _months_ago_dash(today, 3)
    print(f"[settings] 日期范围: 近 {days} 天 | 阶段: {stages_selected if stages_selected else '全部'} | 中标/成交结果保留: 近3个月")

    all_sources = SOURCES + custom_sources + [SZGGZY]
    only_keys = set(k.strip() for k in (args.only or "").split(",") if k.strip()) if args.only else None
    all_items = []
    errors = []
    auto_detect = bool(settings.get("auto_detect", True))
    total_ai_calls = 0
    total_detected = []
    total_reused = []
    total_dynamic = []
    total_skipped = []
    def run_one(src):
        """单源采集（线程池 worker）：返回 (key, parsed_items, stats)。
        支持按源覆盖回溯窗口（src.days）：更新慢的栏目（如深圳住建局建设监督）用更大窗口。"""
        key = src.get("key")
        src_days = int(src.get("days") or 0) or days
        if src_days != days:
            src_cutoff_d = today - timedelta(days=src_days)
            src_cutoff = src_cutoff_d.strftime("%Y%m%d")
            src_cutoff_dash = src_cutoff_d.strftime("%Y-%m-%d")
        else:
            src_cutoff, src_cutoff_dash = cutoff, cutoff_dash
        if key in ("ccgp", "csg"):
            parsed = parse_source(src, src_cutoff, src_days)
            stats = {"ok": sum(1 for e in parsed if "error" not in e),
                     "fail": sum(1 for e in parsed if "error" in e),
                     "dynamic": False, "ai_calls": 0, "detected": False,
                     "skipped": False, "reused": False}
        elif key == "szggzy":
            parsed = parse_szggzy(src, src_cutoff_dash, end_dash, src_days, keywords)
            stats = {"ok": sum(1 for e in parsed if "error" not in e),
                     "fail": sum(1 for e in parsed if "error" in e),
                     "dynamic": False, "ai_calls": 0, "detected": False,
                     "skipped": False, "reused": False}
        elif key == "yfbzb":
            parsed = parse_yfbzb(src, src_cutoff_dash, end_dash)
            stats = {"ok": len(parsed), "fail": 0,
                     "dynamic": False, "ai_calls": 0, "detected": False,
                     "skipped": False, "reused": False}
        elif key == "szwater_zb":
            # 该站列表页只展示最新公告，用户业务关键词项目（会议/LED屏等）会从列表前几页消失；
            # 先抓列表页最新全量，再按站内搜索关键词深挖历史，两者互补。
            parsed, _lst = parse_custom_source(src, src_cutoff, root, auto_detect)
            search_items = parse_szwater_search(src, src_cutoff_dash, end_dash)
            parsed = (parsed if isinstance(parsed, list) else []) + search_items
            stats = {"ok": sum(1 for e in parsed if "error" not in e),
                     "fail": sum(1 for e in parsed if "error" in e),
                     "dynamic": False, "ai_calls": 0, "detected": False,
                     "skipped": False, "reused": False}
        elif key in ("szu", "szu_bidding"):
            # 深圳大学招投标管理中心：列表页内嵌全量公告 JSON（var datanews），
            # 支持多栏目（招标公告/中标公示/采购意向公开），纯规则 0 AI 调用。
            parsed = parse_szu_datanews(src, src_cutoff_dash, end_dash)
            stats = {"ok": len(parsed), "fail": 0,
                     "dynamic": False, "ai_calls": 0, "detected": False,
                     "skipped": False, "reused": False}
        elif key == "crcement":
            # 华润建材·网上招采平台：API 列表（采购公告/投标邀请/延长报价），
            # 站点 TLS 旧协议需 legacy 选项，纯规则 0 AI 调用。
            parsed = parse_crcement(src, src_cutoff_dash, end_dash)
            stats = {"ok": len(parsed), "fail": 0,
                     "dynamic": False, "ai_calls": 0, "detected": False,
                     "skipped": False, "reused": False}
        elif key == "ciesco":
            # 中交招商局电子招标采购平台：API 列表（采购公告/评审结果/项目结果/项目终止），
            # 请求带 WAF 签名（X-Timestamp + X-Authorization），纯规则 0 AI 调用。
            parsed = parse_ciesco(src, src_cutoff_dash, end_dash)
            stats = {"ok": len(parsed), "fail": 0,
                     "dynamic": False, "ai_calls": 0, "detected": False,
                     "skipped": False, "reused": False}
        else:
            parsed, stats = parse_custom_source(src, src_cutoff, root, auto_detect)
        return key, parsed, stats

    # 全局并发限制：最多同时并发 2 个网站采集，避免一次性全部网站同时跑导致卡死/被封
    targets = [s for s in all_sources if not (only_keys and s.get("key") not in only_keys)]
    results = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        futs = [ex.submit(run_one, s) for s in targets]
        for fut in concurrent.futures.as_completed(futs):
            try:
                key, parsed, stats = fut.result()
            except Exception as exc:  # noqa: BLE001
                print(f"\033[31m[源] 未知异常: {exc}\033[0m", file=sys.stderr)
                continue
            results[key] = (parsed, stats)
    # 按源顺序汇总输出（日志有序）
    for src in all_sources:
        key = src.get("key")
        if key not in results:
            continue
        parsed, stats = results[key]
        if key not in ("ccgp", "csg", "szggzy"):
            total_ai_calls += stats.get("ai_calls", 0)
            if stats.get("detected"):
                total_detected.append(src.get("name", key))
            if stats.get("reused"):
                total_reused.append(src.get("name", key))
            if stats.get("dynamic"):
                total_dynamic.append(src.get("name", key))
            if stats.get("skipped"):
                total_skipped.append(src.get("name", key))
        errs = [e for e in parsed if "error" in e]
        if errs:
            errors.extend(errs)
        parsed = [e for e in parsed if "error" not in e]
        # 采集日志增强：每条数据源结束打印 成功/失败 + 静态/动态标记
        kind_mark = "\033[31mJS动态-跳过\033[0m" if stats.get("dynamic") else "静态网页"
        flag = ""
        if stats.get("skipped"):
            flag = " [已关闭AI探测-跳过]"
        elif stats.get("detected"):
            flag = " [自动探测回填]"
        elif stats.get("reused"):
            flag = " [复用已存选择器]"
        print(f"[源] {src['name']}: 成功 {stats.get('ok', len(parsed))} 条 / 失败 {stats.get('fail', 0)} 条 | {kind_mark}{flag}")
        for it in parsed:
            it["source"] = key
            it["source_name"] = src["name"]
            it["source_kind"] = src["kind"]
            if not src.get("filter", True):
                it["_nofilter"] = True
                it["_src_province"] = src.get("source_province", "") or ""
        all_items.extend(parsed)
    print(f"[ai] 本次 AI 调用次数: {total_ai_calls}（纯规则探测，0 积分）"
          + (f" | 触发探测: {', '.join(total_detected)}" if total_detected else "")
          + (f" | 复用已存: {', '.join(total_reused)}" if total_reused else "")
          + (f" | 动态跳过: {', '.join(total_dynamic)}" if total_dynamic else "")
          + (f" | 开关跳过: {', '.join(total_skipped)}" if total_skipped else ""))

    # 去重：优先使用公告详情 url 作为唯一 key；
    # 对 url 不变、靠参数加载内容的站点，叠加标题+发布日期做二次去重，避免重复入库
    seen_url = {}
    seen_td = set()
    unique = []
    for it in all_items:
        u = it.get("url") or ""
        td = (it["title"], it.get("date", ""))
        if u.startswith("http"):
            if u not in seen_url:
                seen_url[u] = {td}
                unique.append(it)
            elif td not in seen_url[u]:
                seen_url[u].add(td)
                unique.append(it)
        else:
            if td in seen_td:
                continue
            seen_td.add(td)
            unique.append(it)

    # 过滤：关键词（标题/正文）+ 省份 + 阶段多选
    # 2026-11-09 用户要求：所有源统一按关键词过滤；标题未中时抓详情页正文匹配（4 线程并发，纯规则 0 积分）；
    # 与关键词无关的公告（如深圳地铁"柴油购置/劳保用品"）一律不再收录。
    filtered = []
    content_pending = []
    per_source_checked = {}
    global_checked = 0
    for it in unique:
        stage = match_stage(it["title"])
        it["stage"] = stage
        if stages_selected and stage not in stages_selected:
            continue
        # 已出结果的中标/成交公告仅保留近3个月；规划/招标/更正（含废标流标）/候选人公示全收
        if not _keep_result(it, result_cutoff_dash):
            continue
        # 省份：标题内省名优先，否则用源级省份兜底（官方平台标题常不带省名，不再因省份缺失丢弃）
        it["province"] = match_province(it["title"]) or it.get("_src_province", "") or ""
        # 全量收录源（filter=False）：不因未命中关键词漏掉仍在进行的项目，直接收录
        if it.get("_nofilter"):
            filtered.append(it)
            continue
        # 关键词：标题命中直接收；标题未中时进正文检查队列（每源/全局限量）
        hits = match_keywords(it["title"], keywords)
        if hits:
            it["matched_keywords"] = hits
            it["match_scope"] = "title"
            filtered.append(it)
            continue
        src_key = it.get("source", "")
        per_src = per_source_checked.get(src_key, 0)
        if per_src < PER_SOURCE_CONTENT_LIMIT and global_checked < GLOBAL_CONTENT_LIMIT:
            per_source_checked[src_key] = per_src + 1
            global_checked += 1
            content_pending.append(it)
    # 并发抓详情页正文做兜底匹配（正文仍无关键词的不收录）
    if content_pending:
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            futs = {ex.submit(_match_content, it.get("url", ""), keywords): it for it in content_pending}
            for fut in concurrent.futures.as_completed(futs):
                it = futs[fut]
                hits = fut.result()
                if hits:
                    it["matched_keywords"] = hits
                    it["match_scope"] = "content"
                    filtered.append(it)

    # 乙方宝是聚合补充源：与已有官方源同标题+日期的项目不再重复收录（官方源在前，乙方宝在后）
    # 2026-11-19 升级：跨源同标题+同日期也去重（如深圳交易中心 vs 阳光采购、ccgp vs 省级站），
    # 按源优先级保留官方源；不同公告阶段（中标/定标/更正）标题不同不受影响。
    SRC_PRIORITY = {
        "ccgp": 1, "szggzy": 2, "cq_zbtb": 2, "sd_ggzy": 2, "nx_ggzy": 2,
        "fj_ggzy_zfcg": 2, "fj_ggzy_gcjs": 2, "hen_ggzy": 2, "hlj_ggzy": 2,
        "zjj_sz": 2, "csg": 2, "szygcgpt": 3, "szmc_zbinfo": 3, "szmc_cgfuwu": 3,
        "yfbzb": 4,
    }
    def _src_pri(src: str) -> int:
        return SRC_PRIORITY.get(src, 5)
    seen_td_final = {}
    filtered_dedup = []
    for it in filtered:
        td = (it["title"], it.get("date", ""))
        if td in seen_td_final:
            # 已有同标题+同日期条目：保留优先级更高的源（数字小优先）；同优先级保留先出现的
            if _src_pri(it.get("source", "")) < _src_pri(seen_td_final[td].get("source", "")):
                filtered_dedup.remove(seen_td_final[td])
                seen_td_final[td] = it
                filtered_dedup.append(it)
            continue
        seen_td_final[td] = it
        filtered_dedup.append(it)
    filtered = filtered_dedup

    filtered.sort(key=lambda x: (x["date"], x["source"]), reverse=True)

    # ===== 招标要求（评标方式）+ 资质匹配（雅乐可投）=====
    # 只对本次新抓的招标/采购类 ccgp 公告抓正文（0 AI 成本），已扫描过的条目跳过，天然增量。
    if not args.no_detail_enrich:
        try:
            enrich_bid_requirements(filtered, max_items=args.enrich_max, log=_log)
        except Exception as exc:  # noqa: BLE001
            _log(f"\033[31m[规则] 招标要求/资质匹配异常（{exc}），跳过该步骤\033[0m")

    # ===== ciesco 详情正文补充 =====
    # 招商局详情页是 SPA（旧路由缺参数导致官网详情页空白），列表接口不含正文。
    # 对已收录的 ciesco 条目调用官网详情接口（nonTender 系列，WAF 签名）抓正文存 item["detail"]，
    # 前端列表卡片直接展示，不点开也能看。失败跳过，不影响主流程。
    ciesco_detail_items = [it for it in filtered if it.get("source") == "ciesco" and it.get("_ciesco_meta") and it.get("_ciesco_meta", {}).get("guid")]
    if ciesco_detail_items and not args.no_ciesco_detail:
        _log(f"\033[36m[详情] 站点「招商局集团电子招标采购交易平台」：对 {len(ciesco_detail_items)} 条已收录公告抓详情正文\033[0m")
        # 并发过高会触发 WAF 403 概率拦截（实测 4 线程批量几乎全 403），
        # 降为 2 线程 + 接口内加大重试间隔，提高成功覆盖率。
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            futs = {ex.submit(_ciesco_fetch_detail_one, it): it for it in ciesco_detail_items}
            for fut in concurrent.futures.as_completed(futs):
                it = futs[fut]
                try:
                    fut.result()
                except Exception as exc:  # noqa: BLE001
                    _log(f"\033[33m[详情] 招商局详情抓取失败（{exc}），跳过\033[0m")

    # ===== 累积合并：读取历史 data.json，与新抓取结果合并（url 优先，同 url 再按标题+日期） =====
    # 每次抓取只覆盖窗口内数据，历史通过累积保留 → 回溯天数加大后看板能显示更久之前的数据
    def merge_key(it):
        u = it.get("url") or ""
        if u.startswith("http"):
            return ("u", u, it.get("title", ""), it.get("date", ""))
        return ("td", it.get("title", ""), it.get("date", ""))
    data_path = os.path.join(data_dir, "data.json")
    prev_items = []
    prev_new_count = 0
    if os.path.exists(data_path):
        try:
            with open(data_path, encoding="utf-8") as f:
                prev_payload = json.load(f)
            prev_items = prev_payload.get("items", []) or []
            prev_new_count = prev_payload.get("new_count", 0) or 0
        except Exception:
            prev_items = []
    merged = {}
    if args.no_history:
        # 重建模式：不读历史 data.json，仅用本次过滤结果（清理历史无关数据后首跑使用）
        fresh_keys = set()
        for it in filtered:
            # 保护已有详情：新抓条目若未带详情（--no-ciesco-detail 或接口失败），
            # 沿用历史条目已抓到的 detail/_ciesco_meta，避免每日增量覆盖丢失详情。
            old = merged.get(merge_key(it))
            if old and isinstance(old, dict):
                for f in ("detail", "_ciesco_meta", "bid_method", "qual_ok",
                          "qual_text", "_qual_scanned"):
                    if f in old and not it.get(f):
                        it[f] = old[f]
            merged[merge_key(it)] = it
            fresh_keys.add(merge_key(it))
    else:
        for it in prev_items:
            if isinstance(it, dict) and it.get("title"):
                # 历史累积同样应用规则：清理超过3个月的已出结果中标/成交公告
                if not _keep_result(it, result_cutoff_dash):
                    continue
                merged[merge_key(it)] = it
        fresh_keys = set()
        for it in filtered:
            # 保护已有详情（正常增量合并同样生效）：新抓条目若未带详情
            # （--no-ciesco-detail 或接口失败），沿用历史条目已抓到的
            # detail/_ciesco_meta，避免每日增量/补跑覆盖丢失详情。
            old = merged.get(merge_key(it))
            if old and isinstance(old, dict):
                for f in ("detail", "_ciesco_meta", "bid_method", "qual_ok",
                          "qual_text", "_qual_scanned"):
                    if f in old and not it.get(f):
                        it[f] = old[f]
            merged[merge_key(it)] = it
            fresh_keys.add(merge_key(it))
    # 排序（新的在前），超上限截断保留最近
    merged_items = sorted(merged.values(), key=lambda x: (x.get("date", ""), x.get("source", "")), reverse=True)
    # 上限 50000：加入乙方宝聚合源 + 30 天窗口后扩容，兼顾收录全与单文件体积
    if len(merged_items) > 50000:
        merged_items = merged_items[:50000]
    # ===== 合并后跨源去重（2026-11-19）=====
    # 同一项目可能被多个官方源重复收录（如深圳交易中心 vs 中国政府采购网、山东站内多条），
    # 且各源发布日期可能相差 1 天（平台同步延迟）。规则：标题完全一致 + 日期相差 <=1 天
    # 视为同一公告，按源优先级保留一条。不同公告阶段（中标/定标/更正等）标题不同，不受影响。
    def _norm_title(t):
        return "".join((t or "").split()).lower()
    dedup_merged = []
    title_index = {}
    for it in merged_items:
        t = _norm_title(it.get("title", ""))
        if not t:
            dedup_merged.append(it)
            continue
        d = it.get("date", "")
        cands = title_index.get(t)
        if cands is None:
            title_index[t] = [it]
            dedup_merged.append(it)
            continue
        merged_dup = False
        for j, prev in enumerate(cands):
            pd = prev.get("date", "")
            same_day = (d == pd)
            diff_one = (abs((datetime.strptime(d, "%Y-%m-%d") - datetime.strptime(pd, "%Y-%m-%d")).days) <= 1) if d and pd else False
            if same_day or diff_one:
                # 冲突：保留源优先级更高者；同源保留日期更新者；其余保留先出现者
                cur_pri = SRC_PRIORITY.get(it.get("source", ""), 5)
                prev_pri = SRC_PRIORITY.get(prev.get("source", ""), 5)
                replace = False
                if cur_pri < prev_pri:
                    replace = True
                elif cur_pri == prev_pri and d > pd:
                    replace = True
                elif cur_pri == prev_pri and d == pd:
                    # 同源同日期的重复条目：优先保留信息更完整者
                    # （新抓取的 ciesco 条目带 _ciesco_meta/detail 与真实跳转 URL，旧路由条目仅 guid）
                    cur_rich = bool(it.get("detail")) or bool(it.get("_ciesco_meta"))
                    prev_rich = bool(prev.get("detail")) or bool(prev.get("_ciesco_meta"))
                    if cur_rich and not prev_rich:
                        replace = True
                if replace:
                    dedup_merged.remove(prev)
                    cands[j] = it
                    dedup_merged.append(it)
                merged_dup = True
                break
        if not merged_dup:
            cands.append(it)
            dedup_merged.append(it)
    filtered = dedup_merged

    # ===== 招标要求标记（竞价 / 最低价 / 综合评分）=====
    # 标题信号对全库（含历史累积）都适用，纯规则 0 AI 成本，因此对每条都重算一遍；
    # 已由详情正文识别出的结果优先保留（正文比标题更准）。
    for it in filtered:
        if not it.get("bid_method"):
            bm = _extract_bid_method(it.get("title", ""), "")
            if bm:
                it["bid_method"] = bm
    _bm_stat = {}
    for it in filtered:
        bm = it.get("bid_method") or ""
        if bm:
            _bm_stat[bm] = _bm_stat.get(bm, 0) + 1
    if _bm_stat:
        _log(f"[规则] 招标要求标记：{_bm_stat}")

    # ===== 已见公告库（去重）：历史抓取过的 (title,date) 不再算新增 =====
    seen_path = os.path.join(data_dir, "seen.json")
    seen_keys = set()
    if os.path.exists(seen_path):
        try:
            with open(seen_path, encoding="utf-8") as f:
                seen_keys = set(json.load(f).get("keys", []))
        except Exception:
            seen_keys = set()
    new_count = 0
    for it in filtered:
        k = (it["title"], it["date"])
        it["is_new"] = merge_key(it) in fresh_keys and k not in seen_keys
        if it["is_new"]:
            new_count += 1
    # 更新已见库（本次 key 全部并入，超上限截断保留最近）
    for it in filtered:
        seen_keys.add((it["title"], it["date"]))
    if len(seen_keys) > 50000:
        seen_keys = set(sorted(seen_keys)[-50000:])
    try:
        with open(seen_path, "w", encoding="utf-8") as f:
            json.dump({"updated": today.strftime("%Y-%m-%d %H:%M"),
                       "keys": sorted(seen_keys)}, f, ensure_ascii=False)
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] 写入 seen.json 失败: {exc}", file=sys.stderr)

    payload = {
        "generated_at": today.strftime("%Y-%m-%d %H:%M"),
        "window_days": days,
        "settings": {"date_range_days": days, "stages": stages_selected, "auto_detect": auto_detect},
        "total": len(filtered),
        "new_count": new_count,
        "ai_stats": {"ai_calls": total_ai_calls, "detected": total_detected,
                     "reused": total_reused, "dynamic": total_dynamic, "skipped": total_skipped},
        "items": filtered,
        "errors": errors[:30],
        "sources": [{"key": s["key"], "name": s["name"], "kind": s["kind"]} for s in all_sources],
    }

    data_path = os.path.join(data_dir, "data.json")
    with open(data_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)

    template_path = os.path.join(script_dir, "template.html")
    if not os.path.exists(template_path):
        print(f"[warn] 模板缺失: {template_path}", file=sys.stderr)
    else:
        with open(template_path, encoding="utf-8") as f:
            template = f.read()
        data_json = json.dumps(payload, ensure_ascii=False)
        data_json = data_json.replace("</", "<\\/")
        html_out = template.replace("__DATA__", data_json)
        with open(os.path.join(root, "index.html"), "w", encoding="utf-8") as f:
            f.write(html_out)

    print(json.dumps({
        "scanned": len(unique),
        "matched": len(filtered),
        "by_source": {},
        "data_file": data_path,
        "index_file": os.path.join(root, "index.html"),
        "errors": errors,
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
