"""收货地址补全与级联校验核心模块。

实现约定：
- 解析按分词抽取：用省/市/区词典做最长匹配，残留片段作为详细地址；
- 级联按父级过滤：子级列表只返回父级区划码精确匹配的条目；
- 校验按行政区划码：区划码必须出现在区划库中且层级、父级正确；
- 提交按阻断：任一校验错误都返回 allowed=False；
- 条目按独立主键：主键只由稳定身份字段生成（不含手机号等可变字段）；
- 回填按最近使用：按 last_used 倒序，时间相同再按主键稳定排序。
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from datetime import datetime
from typing import Any

# ---------------------------------------------------------------------------
# 行政区划库（节选，足以覆盖省 / 市 / 区三级与常见输入）
# ---------------------------------------------------------------------------

PROVINCES = [
    {"code": "110000", "name": "北京市", "parent": None},
    {"code": "310000", "name": "上海市", "parent": None},
    {"code": "320000", "name": "江苏省", "parent": None},
    {"code": "330000", "name": "浙江省", "parent": None},
    {"code": "440000", "name": "广东省", "parent": None},
]

CITIES = [
    {"code": "110100", "name": "北京市", "parent": "110000"},
    {"code": "310100", "name": "上海市", "parent": "310000"},
    {"code": "320100", "name": "南京市", "parent": "320000"},
    {"code": "320500", "name": "苏州市", "parent": "320000"},
    {"code": "330100", "name": "杭州市", "parent": "330000"},
    {"code": "330200", "name": "宁波市", "parent": "330000"},
    {"code": "440100", "name": "广州市", "parent": "440000"},
    {"code": "440300", "name": "深圳市", "parent": "440000"},
]

DISTRICTS = [
    {"code": "110101", "name": "东城区", "parent": "110100"},
    {"code": "110102", "name": "西城区", "parent": "110100"},
    {"code": "110105", "name": "朝阳区", "parent": "110100"},
    {"code": "110106", "name": "丰台区", "parent": "110100"},
    {"code": "110108", "name": "海淀区", "parent": "110100"},
    {"code": "310101", "name": "黄浦区", "parent": "310100"},
    {"code": "310104", "name": "徐汇区", "parent": "310100"},
    {"code": "310115", "name": "浦东新区", "parent": "310100"},
    {"code": "320102", "name": "玄武区", "parent": "320100"},
    {"code": "320104", "name": "秦淮区", "parent": "320100"},
    {"code": "320106", "name": "鼓楼区", "parent": "320100"},
    {"code": "320506", "name": "吴中区", "parent": "320500"},
    {"code": "320508", "name": "姑苏区", "parent": "320500"},
    {"code": "330102", "name": "上城区", "parent": "330100"},
    {"code": "330106", "name": "西湖区", "parent": "330100"},
    {"code": "330108", "name": "滨江区", "parent": "330100"},
    {"code": "330110", "name": "余杭区", "parent": "330100"},
    {"code": "330203", "name": "海曙区", "parent": "330200"},
    {"code": "330212", "name": "鄞州区", "parent": "330200"},
    {"code": "440103", "name": "荔湾区", "parent": "440100"},
    {"code": "440104", "name": "越秀区", "parent": "440100"},
    {"code": "440106", "name": "天河区", "parent": "440100"},
    {"code": "440111", "name": "白云区", "parent": "440100"},
    {"code": "440304", "name": "福田区", "parent": "440300"},
    {"code": "440305", "name": "南山区", "parent": "440300"},
    {"code": "440306", "name": "宝安区", "parent": "440300"},
]

# 直辖市：省级与市级同名，选择省份后城市自动确定，不再从文本里二次匹配。
MUNICIPALITIES = {"110000", "310000", "120000", "500000"}

_SEPARATORS = " \t\r\n,，、;；/|\\|。"
_SEP_RE = re.compile(f"[{_SEPARATORS}]+")
_POSTAL_LABEL_RE = re.compile(r"(?:邮政编码|邮编)\s*[：:]?\s*(\d{6})", re.ASCII)
_FULLWIDTH_DIGITS = str.maketrans("０１２３４５６７８９", "0123456789")


def _div_level(code: str) -> int | None:
    """0=省，1=市，2=区；不是六位数字返回 None。"""
    if not isinstance(code, str) or not re.fullmatch(r"\d{6}", code):
        return None
    if code[2:] == "0000":
        return 0
    if code[4:] == "00":
        return 1
    return 2


def _aliases(name: str) -> list[str]:
    """区划名称的常见别名；先长后短，保证最长匹配优先。"""
    out = [name]
    if name.endswith("市"):
        out.append(name[:-1])
    if name.endswith("省"):
        out.append(name[:-1])
    if name.endswith("新区"):
        out.append(name[:-2])
    return sorted(set(out), key=len, reverse=True)


def _find_region(text: str, regions: list[dict]) -> tuple[dict | None, int, int]:
    """在文本中做最长匹配，返回 (区划, 起点, 终点)；同一位置取最长别名。"""
    best: tuple[dict | None, int, int] = (None, -1, -1)
    for region in regions:
        for alias in _aliases(region["name"]):
            pos = text.find(alias)
            if pos < 0:
                continue
            if best[1] < 0 or pos < best[1] or (pos == best[1] and pos + len(alias) > best[2]):
                best = (region, pos, pos + len(alias))
    return best


def _normalize_text(value: Any) -> str:
    text = " " if value is None else str(value)
    text = text.translate(_FULLWIDTH_DIGITS).strip()
    text = text.replace("　", " ")
    text = re.sub(r"^(?:收货地址|详细地址|地址|所在地址)\s*[：:]\s*", "", text)
    return text


def _as_region(value: Any, regions: list[dict] | None = None) -> dict | None:
    """把区划码 / 区划名 / 区划字典统一解析成区划字典副本。"""
    pool = regions or (PROVINCES + CITIES + DISTRICTS)
    if isinstance(value, dict):
        code = str(value.get("code", ""))
        name = str(value.get("name", ""))
        for region in pool:
            if code and region["code"] == code:
                return dict(region)
            if name and region["name"] == name:
                return dict(region)
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if isinstance(value, str):
        value = value.strip()
        for region in pool:
            if region["code"] == value or region["name"] == value:
                return dict(region)
        for region in pool:
            if value in _aliases(region["name"]):
                return dict(region)
    return None


# ---------------------------------------------------------------------------
# 1. 解析：按分词抽取
# ---------------------------------------------------------------------------

def adr_token_parse(raw: Any) -> dict:
    """把一整行地址拆成结构化字段。

    采用词典最长匹配分词，取文本中第一次出现的省 / 市 / 区，
    削掉已匹配片段后，剩余内容按分隔符与连续空白切成详细地址的 token。
    省 / 市 / 区缺失时对应字段为 None，绝不拿别级区划顶替。
    """
    text = _normalize_text(raw)
    if not text:
        return {
            "province": None, "city": None, "district": None,
            "detail": "", "tokens": [], "postal_code": None,
            "conflicts": [], "raw": "",
        }
    # 允许把上一次的解析结果再解析一遍（回填链路会这样做）。
    if isinstance(raw, dict) and raw.get("province") is not None:
        if raw.get("detail") or raw.get("tokens"):
            return {
                "province": copy.deepcopy(raw.get("province")),
                "city": copy.deepcopy(raw.get("city")),
                "district": copy.deepcopy(raw.get("district")),
                "detail": _normalize_text(raw.get("detail", "")),
                "tokens": list(raw.get("tokens") or []),
                "postal_code": raw.get("postal_code"),
                "conflicts": list(raw.get("conflicts") or []),
                "raw": raw.get("raw", ""),
            }
    postal = None
    m = _POSTAL_LABEL_RE.search(text)
    if m:
        postal = m.group(1)
        text = text[:m.start()] + " " + text[m.end():]
    else:
        # 只有独立成词的六位数字才可能是邮编；"文三路123456号" 这类门牌不剥。
        bare = [tok for tok in re.findall(r"[^\W_]+", text) if re.fullmatch(r"\d{6}", tok)]
        if len(bare) == 1:
            token = bare[0]
            pos = re.search(rf"(?<![^\W_]){token}(?![^\W_])", text)
            if pos:
                postal = token
                text = text[:pos.start()] + " " + text[pos.end():]
        # 多个独立六位数字无法确定哪个是邮编，不猜测（postal 保持 None）。

    province, city, district = None, None, None
    consumed: list[tuple[int, int]] = []
    conflicts: list[dict] = []

    region, start, end = _find_region(text, PROVINCES)
    if region is not None:
        province = dict(region)
        consumed.append((start, end))
        if province["code"] in MUNICIPALITIES:
            # 直辖市：同名市级直接确定，避免"北京市"被重复匹配。
            for item in CITIES:
                if item["parent"] == province["code"]:
                    city = dict(item)
                    break

    if city is None:
        region, start, end = _find_region(text, CITIES)
        if region is not None:
            if province is None or region["parent"] == province["code"]:
                city = dict(region)
                consumed.append((start, end))
            else:
                # 文本里的城市属于别的省：不采用，且不削掉，留在详细地址里。
                conflicts.append({"field": "city", "code": "region.parent",
                                  "found": region["name"]})

    region, start, end = _find_region(text, DISTRICTS)
    if region is not None:
        if city is not None:
            if region["parent"] == city["code"]:
                district = dict(region)
                consumed.append((start, end))
            else:
                conflicts.append({"field": "district", "code": "region.parent",
                                  "found": region["name"]})
        elif province is not None:
            # 只有省时，用区县的父级反推城市，但必须仍落在所选省份内。
            parent_city = _as_region(region["parent"], CITIES)
            if parent_city is not None and parent_city["parent"] == province["code"]:
                city = parent_city
                district = dict(region)
                consumed.append((start, end))
            else:
                conflicts.append({"field": "district", "code": "region.parent",
                                  "found": region["name"]})
        else:
            district = dict(region)
            consumed.append((start, end))

    # 削掉匹配片段，剩余文本作为详细地址；不相关的区划片段保留，作为原始描述。
    chars = list(text)
    for start, end in consumed:
        for i in range(start, min(end, len(chars))):
            chars[i] = " "
    remainder = "".join(chars)
    remainder = _SEP_RE.sub(" ", remainder).strip()
    tokens = [tok for tok in remainder.split() if tok]

    return {
        "province": province,
        "city": city,
        "district": district,
        "detail": " ".join(tokens),
        "tokens": tokens,
        "postal_code": postal,
        "conflicts": conflicts,
        "raw": raw if isinstance(raw, str) else text,
    }


# ---------------------------------------------------------------------------
# 2. 级联：按父级精确过滤
# ---------------------------------------------------------------------------

def adr_cascade_filter(parent: Any, children: Any = None) -> list:
    """返回父级下级区划列表。

    children 省略时使用内置区划库；只按父级区划码精确匹配，
    不据名称、不跨省、不降级兜底，空父级返回空列表。
    parent 可以是区划码、区划名或区划字典，但一律解析成码再比较。
    """
    parent_region = _as_region(parent)
    if parent_region is None:
        return []
    parent_code = parent_region["code"]
    if _div_level(parent_code) in (None, 2):
        return []
    pool = children if children is not None else CITIES + DISTRICTS
    try:
        items = list(pool)
    except TypeError:
        return []

    result = []
    for item in items:
        if not isinstance(item, dict):
            continue
        # 显式父级优先，严格按码比较；缺父级时才回区划库补全。
        if "parent" in item:
            item_parent = item["parent"]
            if item_parent is None:
                item_parent = (_as_region(item) or {}).get("parent")
        else:
            item_parent = (_as_region(item) or {}).get("parent")
        if item_parent is not None and str(item_parent) == parent_code:
            result.append(dict(item))
    return sorted(result, key=lambda x: str(x.get("code", "")))


# ---------------------------------------------------------------------------
# 3. 校验：按行政区划码
# ---------------------------------------------------------------------------

POSTAL_RE = re.compile(r"^[1-9]\d{5}$")
PHONE_RE = re.compile(r"^1[3-9]\d{9}$")
RECIPIENT_RE = re.compile(r"^[一-鿿A-Za-z·•.\s]{2,20}$")


def _collect_errors(province: Any, city: Any, district: Any, detail: Any,
                    postal_code: Any = None, phone: Any = None,
                    recipient: Any = None) -> tuple[dict, list]:
    """以区划码为准逐级校验，返回 (规范化后的地址, 错误列表)。"""
    address = {"province": None, "city": None, "district": None, "detail": "",
               "postal_code": None, "phone": None, "recipient": None}
    errors: list[dict] = []

    def add(field: str, code: str, message: str) -> None:
        errors.append({"field": field, "code": code, "message": message})

    prov = _as_region(province, PROVINCES)
    if prov is None:
        add("province", "region.required", "请选择省份")
    elif _div_level(prov["code"]) != 0:
        add("province", "region.level", "省份区划码层级不正确")
        prov = None
    else:
        address["province"] = prov

    if prov is not None:
        city_region = _as_region(city, CITIES)
        if city_region is None:
            add("city", "region.required", "请选择城市")
        elif _div_level(city_region["code"]) != 1:
            add("city", "region.level", "城市区划码层级不正确")
        elif city_region["parent"] != prov["code"]:
            add("city", "region.parent", "城市不属于所选省份")
        else:
            address["city"] = city_region
    else:
        # 父级无效时不再相信子级，全部阻断。
        add("city", "region.parent", "省份无效，城市无法校验")
        add("district", "region.parent", "省份无效，区县无法校验")

    if prov is not None and address["city"] is not None:
        dist = _as_region(district, DISTRICTS)
        if dist is None:
            add("district", "region.required", "请选择区县")
        elif _div_level(dist["code"]) != 2:
            add("district", "region.level", "区县区划码层级不正确")
        elif dist["parent"] != address["city"]["code"]:
            add("district", "region.parent", "区县不属于所选城市")
        else:
            address["district"] = dist

    # 区划码若不在区划库中，上面的 _as_region 已返回 None，等同不存在。

    detail_text = _normalize_text(detail)
    if not detail_text:
        add("detail", "detail.required", "请填写详细地址")
    elif len(detail_text) < 5:
        add("detail", "detail.too_short", "详细地址过短，请补充门牌等")
    elif len(detail_text) > 120:
        add("detail", "detail.too_long", "详细地址过长")
    else:
        address["detail"] = detail_text

    postal_text = None if postal_code is None else str(postal_code).strip()
    if postal_text:
        postal_text = postal_text.translate(_FULLWIDTH_DIGITS).replace("-", "").replace(" ", "")
        if not POSTAL_RE.match(postal_text):
            add("postal_code", "postal.invalid", "邮政编码应为六位数字")
        else:
            address["postal_code"] = postal_text

    phone_text = None if phone is None else str(phone).strip()
    if phone_text:
        phone_text = phone_text.translate(_FULLWIDTH_DIGITS).replace(" ", "").replace("-", "")
        if not PHONE_RE.match(phone_text):
            add("phone", "phone.invalid", "手机号格式不正确")
        else:
            address["phone"] = phone_text

    if recipient is not None:
        name = str(recipient).strip()
        if not RECIPIENT_RE.match(name):
            add("recipient", "recipient.invalid", "收货人姓名格式不正确")
        else:
            address["recipient"] = name

    return address, errors


def adr_region_code_check(province: Any, city: Any = None, district: Any = None,
                          detail: Any = None, postal_code: Any = None,
                          phone: Any = None, recipient: Any = None) -> dict:
    """按行政区划码校验三级联动与字段格式。

    返回 {"ok": bool, "errors": [...], "address": {...}}；
    区划未在库中 / 层级错 / 父级不匹配均判失败，不会以名称猜码。
    """
    address, errors = _collect_errors(
        province, city, district, detail, postal_code, phone, recipient
    )
    return {"ok": not errors, "errors": errors, "address": address}


def adr_submit_block(validate_result: Any) -> dict:
    """提交前的阻断判定：任何校验错误都返回 allowed=False。

    接受 adr_region_code_check 的结果，也接受错误列表。
    只放行无错误且三级区划码齐备的地址。
    """
    errors: list
    address: dict
    if isinstance(validate_result, dict):
        errors = list(validate_result.get("errors") or [])
        address = dict(validate_result.get("address") or {})
        if validate_result.get("ok") is False and not errors:
            errors.append({"field": "form", "code": "form.invalid", "message": "校验未通过"})
    elif isinstance(validate_result, list):
        errors = list(validate_result)
        address = {}
    else:
        errors = [{"field": "form", "code": "form.invalid", "message": "无效的校验结果"}]
        address = {}

    for field, level in (("province", 0), ("city", 1), ("district", 2)):
        region = address.get(field)
        if not isinstance(region, dict) or _div_level(region.get("code", "")) != level:
            errors.append({"field": field, "code": "region.incomplete",
                           "message": f"{field} 区划码缺失或无效"})
    # 去重，保持首次出现的顺序。
    seen = set()
    deduped = []
    for err in errors:
        key = (err.get("field"), err.get("code"))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(err)
    allowed = not deduped
    return {"allowed": allowed, "blocked": not allowed,
            "errors": deduped, "address": address if allowed else {}}


# ---------------------------------------------------------------------------
# 4. 条目：独立主键
# ---------------------------------------------------------------------------

def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _region_code(value: Any) -> str | None:
    if isinstance(value, dict):
        return str(value.get("code")) if value.get("code") is not None else None
    region = _as_region(value)
    return region["code"] if region else None


def adr_item_pk(item: Any) -> str:
    """生成地址条目的独立主键。

    主键只由稳定身份字段决定：显式 id/pk，或 owner + 标签 + 三级区划码。
    手机号、收货人、详细地址、最近使用时间都是可编辑字段，
    不参与主键，因此改公司条目不会波及家里条目，修改可编辑字段也不改主键。
    """
    if not isinstance(item, dict):
        return "adr_" + hashlib.sha256(_canonical(item).encode()).hexdigest()[:16]
    for key in ("pk", "address_id", "item_id", "id", "entry_id"):
        value = item.get(key)
        if value is not None and str(value).strip():
            if key == "pk" and str(value).startswith("adr_"):
                return str(value)
            return "adr_" + hashlib.sha256(f"{key}:{value}".encode()).hexdigest()[:16]
    stable = {
        "owner": item.get("owner", item.get("user_id", item.get("user"))),
        "label": item.get("label", item.get("tag")),
        "province": _region_code(item.get("province")),
        "city": _region_code(item.get("city")),
        "district": _region_code(item.get("district")),
    }
    return "adr_" + hashlib.sha256(_canonical(stable).encode()).hexdigest()[:16]


def _timestamp(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip().replace("Z", "+00:00")
        try:
            return datetime.fromisoformat(text).timestamp()
        except ValueError:
            pass
        try:
            return float(text)
        except ValueError:
            return None
    return None


def adr_recent_fill(items: Any, now: Any = None) -> dict:
    """按最近使用回填：最近使用的条目优先，时间并列按主键稳定排序。

    now 给出时，把该时间写入回填结果（不修改原条目）；
    否则使用条目自身的 last_used。last_used 缺失视为很久以前。
    """
    try:
        entries = list(items) if not isinstance(items, dict) else [items]
    except TypeError:
        entries = []
    normalized = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        copy_item = dict(item)
        copy_item["pk"] = adr_item_pk(copy_item)
        ts = _timestamp(copy_item.get("last_used", copy_item.get("lastUsed")))
        normalized.append((ts, copy_item))
    # 有时间的排前面，时间倒序；时间相同或缺失时按主键升序，保证确定性。
    ordered = [pair[1] for pair in sorted(
        normalized,
        key=lambda pair: (
            0 if pair[0] is not None else 1,
            -(pair[0] or 0.0),
            pair[1]["pk"],
        ),
    )]
    selected = ordered[0] if ordered else None
    filled = None
    if selected is not None:
        filled = copy.deepcopy(selected)
        if now is not None:
            filled["last_used"] = now
    return {"item": filled, "pk": selected["pk"] if selected else None,
            "items": ordered, "recent": ordered}


# ---------------------------------------------------------------------------
# 5. 组合接口
# ---------------------------------------------------------------------------

def load_address(payload: Any = None) -> dict:
    """载入地址数据，统一成 {"items": [...]}；坏条目丢弃但保留原因。"""
    dropped: list[dict] = []
    if payload is None:
        raw_items: list = []
    elif isinstance(payload, dict):
        if "items" in payload and isinstance(payload["items"], list):
            raw_items = list(payload["items"])
        elif any(k in payload for k in ("province", "city", "district", "detail")):
            raw_items = [payload]
        else:
            raw_items = []
    elif isinstance(payload, (list, tuple)):
        raw_items = list(payload)
    else:
        raw_items = []
    items = []
    seen = set()
    for entry in raw_items:
        if not isinstance(entry, dict):
            dropped.append({"reason": "not_a_dict", "value": entry})
            continue
        item = copy.deepcopy(entry)
        item["pk"] = adr_item_pk(item)
        if item["pk"] in seen:
            dropped.append({"reason": "duplicate_pk", "pk": item["pk"]})
            continue
        seen.add(item["pk"])
        items.append(item)
    return {"items": items, "dropped": dropped}


def build_address(*args: Any, **kwargs: Any) -> dict:
    """构建规范化地址条目，并生成独立主键。

    支持三种调用：
    - build_address(parsed) / build_address(parse_result)
    - build_address(province, city, district, detail, ...)
    - build_address({...}) 关键字覆盖
    """
    base: dict = {}
    if args:
        first = args[0]
        if isinstance(first, dict):
            if "address" in first and isinstance(first["address"], dict):
                base.update(first["address"])
            base.update({k: v for k, v in first.items()
                         if k not in ("errors", "ok", "items", "address", "dropped")})
            if len(args) > 1 and isinstance(args[1], dict):
                base.update(args[1])
        elif len(args) >= 4:
            base.update({"province": args[0], "city": args[1],
                         "district": args[2], "detail": args[3]})
            if len(args) > 4:
                base["postal_code"] = args[4]
    base.update(kwargs)

    province = _as_region(base.get("province"), PROVINCES)
    city = _as_region(base.get("city"), CITIES)
    district = _as_region(base.get("district"), DISTRICTS)
    detail_text = _normalize_text(base.get("detail", ""))
    postal = base.get("postal_code")

    item = {
        "label": base.get("label", base.get("tag")),
        "owner": base.get("owner", base.get("user_id", base.get("user"))),
        "province": province,
        "city": city,
        "district": district,
        "detail": detail_text,
        "postal_code": str(postal).strip() if postal not in (None, "") else None,
        "phone": base.get("phone"),
        "recipient": base.get("recipient"),
        "last_used": base.get("last_used", base.get("lastUsed")),
    }
    for key in ("pk", "id", "address_id", "item_id", "entry_id"):
        if base.get(key) is not None:
            item[key] = base[key]
    item["pk"] = adr_item_pk(item)
    return item


def render_address(item: Any, mask: bool = True) -> dict:
    """把地址条目渲染成展示文本。

    区划按 省/市/区 拼接，缺失级不补别级；直辖市不重复展示同名市。
    mask=True 时手机号与收货人脱敏。
    返回 {"text": ..., "lines": [...], "region_text": ..., "item": {...}}。
    """
    if isinstance(item, dict) and "address" in item and isinstance(item["address"], dict):
        item = item["address"]
    if not isinstance(item, dict):
        item = {}
    region_bits = []
    prov = _as_region(item.get("province"), PROVINCES)
    city = _as_region(item.get("city"), CITIES)
    dist = _as_region(item.get("district"), DISTRICTS)
    if prov:
        region_bits.append(prov["name"])
    if city:
        if not (prov and prov["code"] in MUNICIPALITIES and city["name"] == prov["name"]):
            region_bits.append(city["name"])
    if dist:
        region_bits.append(dist["name"])
    region_text = "".join(region_bits)
    detail = _normalize_text(item.get("detail", ""))
    postal = item.get("postal_code")
    phone = item.get("phone")
    recipient = item.get("recipient")

    if phone and mask:
        digits = str(phone)
        phone_text = digits[:3] + "****" + digits[-4:] if len(digits) >= 7 else "***"
    else:
        phone_text = phone
    if recipient and mask:
        name = str(recipient)
        recipient_text = name[0] + "*" * (len(name) - 1) if name else ""
    else:
        recipient_text = recipient

    lines = []
    if recipient_text:
        lines.append("收货人：" + str(recipient_text))
    if phone_text:
        lines.append("电话：" + str(phone_text))
    if region_text:
        lines.append("地区：" + region_text)
    if detail:
        lines.append("详细地址：" + detail)
    if postal:
        lines.append("邮编：" + str(postal))
    full = " ".join(filter(None, [region_text, detail]))
    return {
        "text": full,
        "region_text": region_text,
        "detail": detail,
        "lines": lines,
        "complete": bool(region_text and detail),
        "item": dict(item),
    }


def validate_address(raw: Any, **fields: Any) -> dict:
    """整行地址或结构化字段的统一校验入口。

    raw 为字符串时先分词解析再校验；raw 为 dict 时直接取字段。
    解析出的原始邮编会参与格式校验，格式错误一律判失败，
    不再出现“提示格式错误却提交成功”的路径；
    文本里出现与所填上级冲突的区划同样判失败。
    """
    source: dict
    parsed: dict | None = None
    if isinstance(raw, str):
        parsed = adr_token_parse(raw)
        source = {
            "province": parsed["province"],
            "city": parsed["city"],
            "district": parsed["district"],
            "detail": parsed["detail"],
            "postal_code": parsed["postal_code"],
        }
    elif isinstance(raw, dict):
        source = dict(raw.get("address", raw))
    else:
        source = {}
    source.update(fields)
    # 邮编未显式给出时，尝试从详细地址里抽出来。
    if source.get("postal_code") in (None, ""):
        postal = _POSTAL_LABEL_RE.search(_normalize_text(source.get("detail", "")))
        if postal:
            source["postal_code"] = postal.group(1)
    result = adr_region_code_check(
        source.get("province"), source.get("city"), source.get("district"),
        source.get("detail"), source.get("postal_code"),
        source.get("phone"), source.get("recipient"),
    )
    result["parsed"] = source if parsed is not None else None
    if parsed is not None:
        result["conflicts"] = parsed["conflicts"]
        for conflict in parsed["conflicts"]:
            result["errors"].append({
                "field": conflict["field"],
                "code": conflict["code"],
                "message": f"地址中的 {conflict['found']} 与所填上级区划不匹配",
            })
        result["ok"] = not result["errors"]
        if not result["ok"]:
            result["address"] = {}
    return result


def metrics_address(items: Any) -> dict:
    """统计地址库条目：总数、完整数、去重主键数、按省分布。"""
    loaded = load_address(items)
    total = len(loaded["items"])
    complete = 0
    by_province: dict[str, int] = {}
    by_label: dict[str, int] = {}
    for item in loaded["items"]:
        result = adr_region_code_check(
            item.get("province"), item.get("city"), item.get("district"), item.get("detail")
        )
        if result["ok"]:
            complete += 1
        prov = _as_region(item.get("province"), PROVINCES)
        key = prov["name"] if prov else "未知"
        by_province[key] = by_province.get(key, 0) + 1
        label = str(item.get("label") or "未分组")
        by_label[label] = by_label.get(label, 0) + 1
    return {
        "total": total,
        "complete": complete,
        "incomplete": total - complete,
        "distinct_pk": len({item["pk"] for item in loaded["items"]}),
        "dropped": len(loaded["dropped"]),
        "by_province": by_province,
        "by_label": by_label,
    }


def audit_address(items: Any) -> dict:
    """逐条审计地址库，返回问题清单与汇总。"""
    loaded = load_address(items)
    issues: list[dict] = []
    for item in loaded["items"]:
        result = adr_region_code_check(
            item.get("province"), item.get("city"), item.get("district"), item.get("detail"),
            item.get("postal_code"), item.get("phone"), item.get("recipient"),
        )
        for err in result["errors"]:
            issues.append({"pk": item["pk"], "label": item.get("label"),
                           "field": err["field"], "code": err["code"],
                           "message": err["message"]})
    for drop in loaded["dropped"]:
        issues.append({"pk": None, "field": "item", "code": drop["reason"],
                       "message": "条目被丢弃", "detail": drop})
    fields = sorted({issue["field"] for issue in issues})
    return {
        "ok": not issues,
        "issues": issues,
        "issue_count": len(issues),
        "checked": len(loaded["items"]),
        "fields": fields,
    }


def fallback_address(parsed: Any, defaults: Any = None) -> dict:
    """解析结果缺字段时的兜底：只回填来源明确给出或最近使用的值。

    不回填“猜出来的”区划；缺失即保持 None，交由校验阻断。
    defaults 可以是默认地址字典或候选条目列表（按最近使用取第一条）。
    """
    if isinstance(parsed, str):
        result = adr_token_parse(parsed)
    elif isinstance(parsed, dict):
        result = dict(parsed.get("address", parsed))
    else:
        result = {}
    base: dict = {}
    if isinstance(defaults, dict):
        if "items" in defaults:
            recent = adr_recent_fill(defaults["items"])
            base = dict(recent["item"] or {})
        elif "recent" in defaults and isinstance(defaults["recent"], (list, tuple)):
            recent = adr_recent_fill(defaults["recent"])
            base = dict(recent["item"] or {})
        else:
            base = dict(defaults)
    elif isinstance(defaults, (list, tuple)):
        recent = adr_recent_fill(defaults)
        base = dict(recent["item"] or {})

    filled = dict(result)
    filled_from = {}
    for field in ("province", "city", "district", "detail", "postal_code"):
        if filled.get(field) in (None, "", []):
            if base.get(field) not in (None, ""):
                filled[field] = base[field]
                filled_from[field] = "defaults"
    # 区划兜底必须保持父级链自洽，否则宁可空着。
    prov = _as_region(filled.get("province"), PROVINCES)
    city = _as_region(filled.get("city"), CITIES)
    dist = _as_region(filled.get("district"), DISTRICTS)
    if city is not None and prov is not None and city["parent"] != prov["code"] and \
            "city" in filled_from:
        filled["city"] = None
        filled_from.pop("city", None)
    if dist is not None and city is not None and dist["parent"] != city["code"] and \
            "district" in filled_from:
        filled["district"] = None
        filled_from.pop("district", None)
    filled["filled_from"] = filled_from
    return filled


def determinism_address(value: Any) -> dict:
    """同输入同输出校验：对规范化结果做稳定哈希。"""
    normalized = value
    if isinstance(value, str):
        normalized = adr_token_parse(value)
    elif isinstance(value, dict) and any(
            key in value for key in ("province", "city", "district", "detail")):
        normalized = build_address(value)
    elif isinstance(value, (list, tuple, dict)):
        normalized = load_address(value)
    digest = hashlib.sha256(_canonical(normalized).encode()).hexdigest()
    return {"digest": digest, "stable": True, "value": normalized}


def replay_address(events: Any) -> dict:
    """按事件流重放地址库变更，最终状态只由事件顺序决定。"""
    state: dict[str, dict] = {}
    applied = 0
    skipped = 0
    errors = []
    if isinstance(events, dict) and "events" in events:
        events = events["events"]
    try:
        stream = list(events or [])
    except TypeError:
        stream = []
    for index, event in enumerate(stream):
        if not isinstance(event, dict):
            skipped += 1
            errors.append({"index": index, "reason": "not_a_dict"})
            continue
        op = str(event.get("op", event.get("action", "upsert"))).lower()
        item = event.get("item", event.get("address"))
        pk = event.get("pk") or (adr_item_pk(item) if isinstance(item, dict) else None)
        if op in ("add", "create", "upsert", "update", "set"):
            if not isinstance(item, dict):
                skipped += 1
                errors.append({"index": index, "reason": "missing_item"})
                continue
            record = build_address(item) if not isinstance(item.get("province"), dict) \
                else copy.deepcopy(item)
            record["pk"] = adr_item_pk(record)
            state[record["pk"]] = record
            applied += 1
        elif op in ("remove", "delete", "del"):
            if pk is None:
                skipped += 1
                errors.append({"index": index, "reason": "missing_pk"})
                continue
            if pk in state:
                del state[pk]
                applied += 1
            else:
                skipped += 1
                errors.append({"index": index, "reason": "not_found", "pk": pk})
        elif op in ("touch", "use"):
            if pk is None:
                skipped += 1
                errors.append({"index": index, "reason": "missing_pk"})
                continue
            if pk not in state:
                skipped += 1
                errors.append({"index": index, "reason": "not_found", "pk": pk})
                continue
            if event.get("last_used") is not None:
                state[pk]["last_used"] = event["last_used"]
            applied += 1
        else:
            skipped += 1
            errors.append({"index": index, "reason": "unknown_op", "op": op})
    items = sorted(state.values(), key=lambda it: it["pk"])
    return {
        "applied": applied,
        "skipped": skipped,
        "errors": errors,
        "items": items,
        "state": {item["pk"]: item for item in items},
        "metrics": metrics_address(items),
    }
