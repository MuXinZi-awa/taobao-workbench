# -*- coding: utf-8 -*-
"""cat_push.py — 淘宝发品 HTTP 直推（流水线核心）

设计原则
--------
1. **模板按 catId 存**：`tpl_push/<catId>.json` 存一次成功提交的报文骨架。
2. **用前先校验**：开页面读 window.Json，比对 catProp 键集合 + 类目路径。
   一致 → 直接用；不一致 → 拒绝提交并报「模板过期，需重新抓」。
3. **风控感知**：提交返回 RGV587 / FAIL_SYS_USER_VALIDATE → 立刻整批停止，
   不回退重试（探测会让冷却时间重新计时）。由调用方等待后再跑。
4. **自愈**：所有失败记入 heal/problems.json 的同类条目，命中已知问题直接给处置建议。

用法
----
    import cat_push
    res = cat_push.run(browser_ctx, items, cat_id='201746501', plan=True)   # 只体检
    res = cat_push.run(browser_ctx, items, cat_id='201746501')              # 真跑
"""
import asyncio
import json
import os
import re
import sys
import time
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
# scripts → pipeline → plugins → workbench → 工具 → OH-WorkSpace（五层）
ROOT = os.path.normpath(os.path.join(HERE, '..', '..', '..', '..', '..'))
TPL_DIR = os.path.join(ROOT, '_工程_workbench', 'tpl_push')
HEAL_DIR = os.path.join(ROOT, '_工程_workbench', 'heal')

# 同目录依赖（视频上传可单独用，也可在这里被流水线调起）
if HERE not in sys.path:
    sys.path.insert(0, HERE)
try:
    from tb_video_upload import AsyncVideoUploader, build_auction_videos
except Exception:                       # 缺这个模块时降级：不发视频，不影响出图出价
    AsyncVideoUploader = None
    build_auction_videos = None

PUBLISH_URL = 'https://item.upload.taobao.com/sell/v2/publish.htm?catId=%s'
SUBMIT_URL = 'https://item.upload.taobao.com/sell/v2/submit.htm'
UPLOAD_URL = ('https://stream-upload.taobao.com/api/upload.api?'
              '_input_charset=utf-8&appkey=tu&folderId=0&picCompress=false&watermark=false')

# 风控特征：命中即整批停
RISK_MARKS = ('RGV587', 'FAIL_SYS_USER_VALIDATE', '被挤爆', 'punish', 'x5secdata')


# ══════════ 模板存取 ══════════
def tpl_path(cat_id):
    return os.path.join(TPL_DIR, 'cat_%s.json' % cat_id)


def load_tpl(cat_id):
    p = tpl_path(cat_id)
    if not os.path.exists(p):
        return None
    with open(p, encoding='utf-8') as f:
        return json.load(f)


def save_tpl(cat_id, tpl):
    os.makedirs(TPL_DIR, exist_ok=True)
    tpl['catId'] = str(cat_id)
    tpl.setdefault('captured_at', time.strftime('%Y-%m-%d %H:%M'))
    with open(tpl_path(cat_id), 'w', encoding='utf-8') as f:
        json.dump(tpl, f, ensure_ascii=False, indent=1)
    return tpl_path(cat_id)


def tpl_from_submit(body_form, cat_id, cat_path=''):
    """从一次真实提交的表单 body 生成模板。"""
    from urllib.parse import parse_qs
    q = parse_qs(body_form)
    jb = json.loads(q['jsonBody'][0])
    return {
        'catId': str(cat_id),
        'catPath': cat_path,
        'catProp_keys': sorted((jb.get('catProp') or {}).keys()),
        'brand_enum': (jb.get('catProp') or {}).get('p-20000'),
        'freight': jb.get('tbExtractWay'),
        'template': jb,
        'source_itemId': jb.get('id'),
    }


# ══════════ 页面探测 ══════════
PROBE_JS = r"""
() => {
  const J = window.Json || {};
  const fv = (J.models && J.models.formValues) || null;
  const s = JSON.stringify(J);
  const mi = s.match(/"id"\s*:\s*"?(\d{9,})"?/);

  // 属性项容器：多选择器取并集。淘宝改过 class 名（sell-component-item-prop-item
  // → sell-catProp-item），而且部分类目根本不渲染 — 写只死一个必翻车。
  const sels = ['div.sell-catProp-item', 'div.sell-component-item-prop-item',
                'div[class*=prop-item]'];
  let nodes = [];
  for (const q of sels) {
    const n = document.querySelectorAll(q);
    if (n.length > nodes.length) nodes = n;
  }
  const props = [...nodes].map(function (b) {
    const lab = b.querySelector('.left-wrap') || b.querySelector('[class*=label]') || b;
    return ((lab.innerText || '') || '').trim().split('\n')[0].slice(0, 12);
  }).filter(Boolean);

  // 就绪判据用 formValues 而不是页面文案：「没有信息」是优化面板的空状态文案，
  // 正常页面天天出现，拿它当骨架屏标志会白等。
  const ready = fv ? Object.keys(fv).length : 0;

  const out = {itemId: mi ? mi[1] : null, props: props, ready: ready,
               propCount: nodes.length, pageLen: (document.body.innerText || '').length};

  // 下面几项是「换店铺/换类目最容易报废」的参数，体检时要用
  try {
    const cp = (fv && fv.catProp) || {};
    out.catPropKeys = Object.keys(cp);
    out.brand = cp['p-20000'] || null;              // 品牌枚举，跨店铺必变
    out.catId = (fv && fv.catId) || null;
    out.freightTpl = (fv && fv.tbExtractWay) ? fv.tbExtractWay.template : null;
    out.hasSku = !!(fv && fv.sku && fv.sku.length);
    out.saleProp = !!(fv && fv.saleProp && fv.saleProp.length);
  } catch (e) {}
  return out;
}
"""


def open_publish_page(ctx, cat_id, timeout_s=45):
    """新开一个发品页并等属性区渲染。返回 (page, itemId, props)。"""
    pg = ctx.new_page()
    pg.goto(PUBLISH_URL % cat_id, wait_until='domcontentloaded', timeout=90000)
    t0 = time.time()
    info = {'itemId': None, 'props': [], 'ready': 0}
    while time.time() - t0 < timeout_s:
        info = pg.evaluate(PROBE_JS)
        if info.get('ready', 0) >= 1:
            break
        pg.wait_for_timeout(1000)
    return pg, info.get('itemId'), info.get('props') or []


# ══════════ 通用自愈：模板 vs 当次页面 ══════════
# 原则：判据只用「页面事实上有什么」，不写死店铺 ID / 类目 ID / 属性键。
# 换店换类目时，同一批现象会重复出现，修法也应该照样成立。

def diagnose_tpl(tpl, page_info):
    """跨店铺 / 跨类目的通用体检。返回 (problems, ok)。

    problems 每条：{'kind', 'detail', 'fixable'}
    kind 都是客观现象，不绑本地环境：
      no_tpl / no_body / cat_mismatch / props_changed /
      brand_mismatch / freight_mismatch / sku_shape
    """
    if not tpl:
        return [{'kind': 'no_tpl', 'detail': '没有模板，需先抓一次真实报文',
                 'fixable': False}], False
    if not tpl.get('template'):
        return [{'kind': 'no_body', 'detail': '模板里没有 jsonBody',
                 'fixable': False}], False

    info = page_info or {}
    probs = []

    # 1) 类目
    tpl_cat, page_cat = str(tpl.get('catId') or ''), str(info.get('catId') or '')
    if tpl_cat and page_cat and tpl_cat != page_cat:
        probs.append({'kind': 'cat_mismatch',
                      'detail': '模板类目 %s ≠ 页面类目 %s' % (tpl_cat, page_cat),
                      'fixable': False})

    # 2) 属性项清单
    got = list(info.get('props') or [])
    rec = tpl.get('page_props')
    if rec and got and set(rec) != set(got):
        probs.append({'kind': 'props_changed',
                      'detail': '页面属性项变化（新增 %s / 消失 %s）'
                                % (sorted(set(got) - set(rec)) or '-',
                                   sorted(set(rec) - set(got)) or '-'),
                      'fixable': False})

    body = tpl.get('template') or {}

    # 3) 品牌枚举 —— 换店铺最常栽，而且可以就地修
    tpl_brand = (body.get('catProp') or {}).get('p-20000')
    page_brand = info.get('brand')
    if isinstance(tpl_brand, dict) and isinstance(page_brand, dict):
        tv, pv = tpl_brand.get('value'), page_brand.get('value')
        if tv and pv and str(tv) != str(pv):
            probs.append({'kind': 'brand_mismatch',
                          'detail': '模板品牌 %s(%s) ≠ 页面 %s(%s)'
                                    % (tv, tpl_brand.get('text'), pv, page_brand.get('text')),
                          'fixable': True})

    # 4) 运费模板 —— 换店铺另一个必栽点
    tpl_fr = (body.get('tbExtractWay') or {}).get('template')
    page_fr = info.get('freightTpl')
    if tpl_fr and page_fr and str(tpl_fr) != str(page_fr):
        probs.append({'kind': 'freight_mismatch',
                      'detail': '模板运费 %s ≠ 页面 %s' % (tpl_fr, page_fr),
                      'fixable': True})

    # 5) SKU 结构错配
    tpl_has_sku = bool((body.get('saleProp') or []) or (body.get('sku') or []))
    page_has_sku = bool(info.get('hasSku'))
    if tpl_has_sku != page_has_sku:
        probs.append({'kind': 'sku_shape',
                      'detail': '模板%s SKU 结构，页面%s'
                                % ('有' if tpl_has_sku else '无',
                                   '有' if page_has_sku else '无'),
                      'fixable': False})

    hard = [p for p in probs if not p['fixable']]
    return probs, not hard


def autofix_tpl(tpl, page_info, probs):
    """把可修项就地改掉，返回 (new_tpl, notes)。不碰不可修项。"""
    import copy
    t = copy.deepcopy(tpl)
    notes = []
    info = page_info or {}
    body = t.get('template') or {}

    for p in probs:
        if p['kind'] == 'brand_mismatch':
            pb = info.get('brand')
            if isinstance(pb, dict) and pb.get('value'):
                cp = body.get('catProp') or {}
                cp['p-20000'] = {'value': pb['value'], 'text': pb.get('text', '')}
                body['catProp'] = cp
                notes.append('品牌已对齐页面：%s' % pb.get('text'))
        elif p['kind'] == 'freight_mismatch':
            pfr = info.get('freightTpl')
            if pfr:
                tw = body.get('tbExtractWay') or {}
                tw['template'] = pfr
                body['tbExtractWay'] = tw
                notes.append('运费模板已对齐页面：%s' % pfr)

    t['template'] = body
    return t, notes


def check_tpl(tpl, page_props):
    """校验模板是否仍适用。返回 (ok, reason)。

    1202 修：原判据拿 catProp_keys（实际填写的属性，3 个）去比页面属性项（含选填，5 个），
    必然误报。正确比法：拿模板记录的页面属性项清单（page_props）去比。
    """
    if not tpl:
        return False, '没有模板，需先抓一次真实报文'
    if not tpl.get('template'):
        return False, '模板里没有 jsonBody'
    keys = tpl.get('catProp_keys') or []
    got = list(page_props or [])
    rec = tpl.get('page_props')
    if rec:
        if set(rec) != set(got):
            added = sorted(set(got) - set(rec))
            removed = sorted(set(rec) - set(got))
            return False, '页面属性项变化（新增 %s / 消失 %s），需重抓报文' % (added or '-', removed or '-')
        return True, 'ok（%d 项属性一致）' % len(got)
    # 旧模板没记 page_props：只要页面属性项数量 >= 已填属性数，就不判过期
    if got and len(got) < len(keys):
        return False, '页面属性项(%d)少于模板已填项(%d)，需重抓' % (len(got), len(keys))
    return True, 'ok（旧模板，未记录页面属性清单，已按包容性放行；建议重抓补记录）'


# ══════════ token ══════════
async def get_tokens(ctx):
    cookies = await ctx.cookies()
    xsrf = next((c['value'] for c in cookies if c['name'].upper() == 'XSRF-TOKEN'
                 and (c.get('domain') or '').lstrip('.') == 'item.upload.taobao.com'), '')
    gpfs = [c['value'] for c in cookies if c['name'] == 'x-gpf-render-trace-id'
            and (c.get('domain') or '').lstrip('.') == 'item.upload.taobao.com']
    gpf = gpfs[-1] if gpfs else ''
    return xsrf, gpf


# ══════════ 图片上传 ══════════
# ══════════ 图片上传缓存 ══════════
IMG_CACHE = os.path.join(TPL_DIR, '_img_cache.json')


def _load_img_cache():
    if os.path.exists(IMG_CACHE):
        try:
            return json.load(open(IMG_CACHE, encoding='utf-8'))
        except Exception:
            return {}
    return {}


def _save_img_cache(c):
    os.makedirs(os.path.dirname(IMG_CACHE), exist_ok=True)
    try:
        json.dump(c, open(IMG_CACHE, 'w', encoding='utf-8'), ensure_ascii=False, indent=0)
    except Exception:
        pass


def _img_key(path):
    st = os.stat(path)
    return '%s|%d|%d' % (os.path.basename(path), st.st_size, int(st.st_mtime))


class RiskHit(Exception):
    """命中阿里风控（验证码/RGV587），调用方应停批冷却。"""
    pass


async def upload_image(ctx, path, use_cache=True):
    """上传到淘宝图片空间，返回 (url, pix)。

    1201 两个坑：
      1) 返回体前带空白/BOM，r.json() 会 JSONDecodeError → 用 text+strip+json.loads
      2) 短时间多次上传会触发 nocaptcha 验证页（HTML，不是 JSON）→ 抛 RiskHit
    同一张图按 (文件名|大小|mtime) 缓存，重跑不重复上传——这是最有效的降频手段。
    """
    key = _img_key(path)
    if use_cache:
        c = _load_img_cache()
        hit = c.get(key)
        if hit and hit.get('url'):
            return hit['url'], hit.get('pix', '750x750')

    data = open(path, 'rb').read()
    r = await ctx.request.post(UPLOAD_URL, multipart={
        'file': {'name': os.path.basename(path), 'mimeType': 'image/png', 'buffer': data}},
        timeout=120000)
    raw = (await r.text()).strip().lstrip('\ufeff')
    if raw[:1] != '{':
        if 'nocaptcha' in raw or 'punish' in raw or 'x5secdata' in raw:
            raise RiskHit('上传接口触发 nocaptcha 验证页')
        raise ValueError('上传返回非 JSON（%d 字节，%s...）' % (len(raw), raw[:60]))
    j = json.loads(raw)
    o = j['object']
    url, pix = o['url'], o.get('pix', '750x750')
    if use_cache:
        c = _load_img_cache()
        c[key] = {'url': url, 'pix': pix}
        _save_img_cache(c)
    return url, pix


# ══════════ 提交 ══════════
def build_body(tpl, item):
    """item = {itemId, title, price, qty, model, url, pix, name}"""
    p = json.loads(json.dumps(tpl['template']))
    p.update({'id': int(item['itemId']), 'title': item['title'],
              'price': str(item['price']), 'quantity': int(item['qty']),
              'catId': int(tpl['catId'])})
    cp = dict(p.get('catProp') or {})
    if tpl.get('brand_enum'):
        cp['p-20000'] = tpl['brand_enum']
    cp['p-21299'] = {'value': -1, 'text': '中国大陆'}
    cp['p-10016'] = item['model']
    p['catProp'] = cp
    p['mainImagesGroup'] = {'images': [
        {'url': item['url'], 'pix': item.get('pix', '750x750'), 'name': item.get('name', 'main.png')},
        {'url': ''}, {'url': ''}, {'url': ''}, {'url': ''}]}
    # 视频：有 contentId 才写进去。auctionVideos 为空时视频是选填项；
    # 一旦有元素，videoType 就变必填（缺了报 CHK_VIDEO_TYPE_MUST_REQUIRED_ERROR）。
    if item.get('videoId') and build_auction_videos:
        av = build_auction_videos(item['videoId'], item.get('videoCover', ''),
                                  item.get('videoUrl', ''))
        if item.get('videoDuration'):
            av[0]['videoInfo']['duration'] = int(item['videoDuration'])
        p['auctionVideos'] = av
    if isinstance(p.get('frontDataLog'), dict):
        p['frontDataLog']['trueItemId'] = int(item['itemId'])
    return p


async def submit_one(ctx, tpl, item, xsrf, gpf, timeout=180000):
    """提交单个。返回 dict(status, itemId, raw)。status ∈ ok / risk / err"""
    p = build_body(tpl, item)
    form = {'catId': tpl['catId'], 'itemId': item['itemId'],
            'jsonBody': json.dumps(p, ensure_ascii=False), 'copyItemMode': '0',
            'globalExtendInfo': json.dumps({'startTraceId': 'dp' + str(item['itemId']),
                                            'skuDecoupling': 'true', 'noIcmp': 'true'})}
    headers = {'accept': 'application/json, text/plain, */*',
               'x-requested-with': 'XMLHttpRequest', 'x-xsrf-token': xsrf,
               'x-gpf-renderid': gpf, 'x-gpf-type': '0',
               'referer': PUBLISH_URL % tpl['catId'],
               'origin': 'https://item.upload.taobao.com'}
    try:
        r = await ctx.request.post(SUBMIT_URL, form=form, headers=headers, timeout=timeout)
        txt = await r.text()
    except Exception as e:
        return {'status': 'err', 'itemId': item.get('itemId'), 'raw': 'EXC %s' % str(e)[:120]}

    if any(m in txt for m in RISK_MARKS):
        return {'status': 'risk', 'itemId': item.get('itemId'), 'raw': txt[:300]}
    m = re.search(r'primaryId=(\d+)', txt)
    if m:
        return {'status': 'ok', 'itemId': item.get('itemId'), 'newId': m.group(1), 'raw': txt[:300]}
    return {'status': 'err', 'itemId': item.get('itemId'), 'raw': txt[:400]}


# ══════════ 编辑模式：改图 / 改视频 / 改价 / 改字段，统一入口 ══════════
# 所有编辑都是同一件事：打开编辑页 → 截获完整提交体 → 只改 jsonBody 里的目标字段 → 直接 POST。
# 为什么不在页面里改：前端校验看的是页面状态而不是报文，会直接拦住（「商品视频 必填项未填」）。
# 为什么手动分段替换：整体 parse_qs + urlencode 重建会破坏报文，报「类目为空或不存在」。

PUBLISH_ITEM_URL = 'https://item.upload.taobao.com/sell/v2/publish.htm?itemId=%s'

# 每种模式关心的字段（供 CLI 和调用方参考，不强制）
EDIT_MODES = {
    'media':  ['mainImagesGroup', 'auctionVideos'],   # 主图 / 视频
    'price':  ['price', 'quantity'],                  # 一口价 / 库存（带 SKU 的要改 sku）
    'info':   ['title', 'catProp'],                   # 标题 / 属性
    'detail': ['descRepublicOfSell', 'desc'],         # 详情
}


async def capture_submit_body(ctx, item_id, timeout_s=60, log=print):
    """打开编辑页，点一次提交把完整 body 截下来，然后 abort（不真提交）。"""
    pg = await ctx.new_page()
    cap = {'body': None}

    async def handler(route, request):
        try:
            cap['body'] = request.post_data
        except Exception as e:
            log('  截获异常: %s' % str(e)[:60])
        try:
            await route.abort()
        except Exception:
            pass

    await pg.route('**/submit.htm*', handler)
    try:
        await pg.goto(PUBLISH_ITEM_URL % item_id, wait_until='domcontentloaded', timeout=90000)
    except Exception as e:
        log('  导航异常: %s' % str(e)[:80])

    t0 = time.time()
    while time.time() - t0 < timeout_s:
        try:
            info = await pg.evaluate(PROBE_JS)
            if info.get('ready', 0) >= 1:
                break
        except Exception:
            pass
        await pg.wait_for_timeout(1000)

    await pg.wait_for_timeout(5000)
    # 点击提交。先试常规点击，不行就用 JS 直接派发（某些类目/子账号下按钮被遮挡）
    clicked = False
    try:
        await pg.get_by_text('提交宝贝信息', exact=True).first.click(timeout=12000)
        clicked = True
    except Exception as e:
        log('  常规点击失败(%s)，改用 JS 派发' % str(e)[:50])
    if not clicked:
        try:
            await pg.evaluate("""() => {
              const vis = e => !!(e.offsetWidth || e.offsetHeight);
              const cand = [...document.querySelectorAll('button,a,div[role=button],span')]
                .filter(e => vis(e) && (e.innerText || '').trim() === '提交宝贝信息');
              if (cand.length) {
                const el = cand[cand.length - 1];
                el.scrollIntoView({block: 'center'});
                el.click();
                return true;
              }
              return false;
            }""")
            clicked = True
            log('  JS 派发已执行')
        except Exception as e:
            log('  JS 派发也失败: %s' % str(e)[:60])
    await pg.wait_for_timeout(6000)
    try:
        await pg.close()
    except Exception:
        pass
    return cap.get('body')


def patch_json_body(body, changes):
    """只替换 jsonBody 的值，其他参数原样保留。changes 会 update 进 jsonBody。"""
    prefix, _, rest = body.partition('jsonBody=')
    raw, sep, suffix = rest.partition('&')
    jb = json.loads(urllib.parse.unquote(raw))
    jb.update(changes)
    njb = urllib.parse.quote(json.dumps(jb, ensure_ascii=False, separators=(',', ':')), safe='')
    return prefix + 'jsonBody=' + njb + (sep + suffix if sep else '')


async def edit_item(ctx, item_id, changes, log=print):
    """统一编辑：截获 → 改 → 直接 POST。

    changes: {'mainImagesGroup': {...}} / {'auctionVideos': [...]} /
             {'price': '99'} / {'title': '...'} …
    返回 {'status': 'ok'|'risk'|'err', 'raw': …}
    """
    log('[编辑] 截获提交体 itemId=%s' % item_id)
    body = await capture_submit_body(ctx, item_id, log=log)
    if not body:
        return {'status': 'err', 'why': '没截获到提交体（页面可能未就绪或被限流）'}

    try:
        nb = patch_json_body(body, changes)
    except Exception as e:
        return {'status': 'err', 'why': '报文改造失败: %s' % str(e)[:100]}

    xsrf, gpf = await get_tokens(ctx)
    if not xsrf or not gpf:
        return {'status': 'err',
                'why': 'token 缺失（xsrf=%s gpf=%s）→ 检查登录态' % (xsrf[:8] or '-', gpf[:8] or '-')}

    headers = {
        'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
        'X-Requested-With': 'XMLHttpRequest',
        'Accept': 'application/json, text/plain, */*',
        'Origin': 'https://item.upload.taobao.com',
        'Referer': PUBLISH_ITEM_URL % item_id,
        'x-xsrf-token': xsrf,
        'x-gpf-renderid': gpf,
        'x-gpf-type': '0',
    }
    r = await ctx.request.post(SUBMIT_URL, data=nb, headers=headers, timeout=180000)
    txt = await r.text()

    if any(m in txt for m in RISK_MARKS):
        return {'status': 'risk', 'raw': txt[:300]}
    if '"success"' in txt or 'successUrl' in txt:
        return {'status': 'ok', 'raw': txt[:300]}
    name, advice = heal_lookup(txt)
    return {'status': 'err', 'raw': txt[:400], 'heal': name, 'advice': advice}


async def attach_docs(ctx, item_id, files, submit=True, timeout_s=60, log=print):
    """给商品挂「技术规格书」（PDF），并跟表单一起提交。

    ★ 必须提交：上传后页面会显示「审核中 xxx.pdf」，但**只是临时状态**，
      不点提交就关页面，文档直接丢。实测两次：单上传不提交 → 重开页就没了。

    页面原文要求：pdf 格式，至多 5 个，每个 10M 以内。
    走的是独立的 POST /sellFile/fileBatchUpload，不在 submit.htm 的 jsonBody 里，
    所以 formValues 里找不到任何 doc/pdf 键 —— 别去 jsonBody 里找。

    返回 {'status': 'ok'|'err', 'uploaded': [...], 'submit': 'ok'|'skip'}
    """
    files = [f for f in (files or []) if os.path.exists(f)][:5]
    if not files:
        return {'status': 'err', 'why': '没有可用文件', 'uploaded': []}

    pg = await ctx.new_page()
    try:
        await pg.goto(PUBLISH_ITEM_URL % item_id, wait_until='domcontentloaded', timeout=90000)
        t0 = time.time()
        while time.time() - t0 < timeout_s:
            try:
                info = await pg.evaluate(PROBE_JS)
                if info.get('ready', 0) >= 1:
                    break
            except Exception:
                pass
            await pg.wait_for_timeout(1000)
        await pg.wait_for_timeout(5000)

        inputs = await pg.query_selector_all(
            'input[type=file][accept*="PDF"], input[type=file][accept*="pdf"]')
        if not inputs:
            inputs = await pg.query_selector_all('input[type=file]')
        log('  找到 %d 个文件输入框' % len(inputs))

        uploaded = []
        for f in files:
            try:
                await inputs[0].set_input_files(f)
                await pg.wait_for_timeout(10000)     # 等上传（页面会出现「审核中」）
                uploaded.append(os.path.basename(f))
                log('  ✓ %s' % os.path.basename(f))
            except Exception as e:
                log('  ✗ %s: %s' % (os.path.basename(f), str(e)[:60]))

        sub = 'skip'
        if uploaded and submit:
            log('  提交（文档必须跟表单一起提交才持久化）')
            try:
                await pg.get_by_text('提交宝贝信息', exact=True).first.click(timeout=15000)
                await pg.wait_for_timeout(18000)
                txt = await pg.evaluate("() => document.body.innerText.replace(/\\s+/g,' ')")
                sub = 'ok' if ('提交成功' in txt or 'success' in txt.lower()) else 'unknown'
                log('  提交结果: %s' % sub)
            except Exception as e:
                log('  提交异常: %s' % str(e)[:80])
                sub = 'err'
        return {'status': 'ok' if uploaded else 'err', 'uploaded': uploaded, 'submit': sub}
    finally:
        try:
            await pg.close()
        except Exception:
            pass


async def switch_category(ctx, item_id, cat_path, timeout_s=90, log=print):
    """把已有商品切到指定类目（走页面「切换类目」弹窗）。

    cat_path: 类目路径列表，从一级开始，最后一个是叶子，例如
        ['工业油品/胶粘/化学/实验室用品', '工业清洗剂', '电子及精密清洗剂']

    ★ 两个必须知道的点
    1. 换类目会**清空原类目的属性**（品牌/型号等要重填）；标题/价格/库存/主图/视频/SKU 保留。
    2. 切完**必须提交**，不提交关页面就丢（跟技术规格书一个道理）。

    返回 {'status': 'ok'|'err', 'catId': ….., 'catName': ….., 'why': …..}
    """
    if not cat_path:
        return {'status': 'err', 'why': '没给类目路径'}

    pg = await ctx.new_page()
    try:
        await pg.goto(PUBLISH_ITEM_URL % item_id, wait_until='domcontentloaded', timeout=90000)
        t0 = time.time()
        while time.time() - t0 < timeout_s:
            try:
                if (await pg.evaluate(PROBE_JS)).get('ready', 0) >= 1:
                    break
            except Exception:
                pass
            await pg.wait_for_timeout(1000)
        await pg.wait_for_timeout(6000)

        # ① 打开弹窗（类名和文字两种路径都试，淘宝改过）
        opened = False
        for how in ('cls', 'text'):
            try:
                if how == 'cls':
                    await pg.locator('button.switch-cate-btn').first.click(timeout=8000)
                else:
                    await pg.get_by_text('切换类目', exact=True).first.click(timeout=8000)
                opened = True
                break
            except Exception:
                continue
        if not opened:
            return {'status': 'err', 'why': '找不到「切换类目」入口'}
        await pg.wait_for_timeout(3500)

        # ② 逐级选（第一级通常已选中，从第二级开始点）
        for name in cat_path[1:] if len(cat_path) > 1 else cat_path:
            hit = False
            for sel in ('text=%s' % name, 'li:has-text("%s")' % name,
                        'span:has-text("%s")' % name):
                try:
                    await pg.locator(sel).first.click(timeout=6000)
                    hit = True
                    break
                except Exception:
                    continue
            if not hit:
                log('  ✗ 没点到类目「%s」' % name)
                return {'status': 'err', 'why': '找不到类目项: %s' % name}
            log('  选中: %s' % name)
            await pg.wait_for_timeout(2800)

        # ③ 确定（可能有二次确认）
        for sel in ('button:has-text("确定")', 'text=确定'):
            try:
                await pg.locator(sel).last.click(timeout=8000)
                break
            except Exception:
                continue
        await pg.wait_for_timeout(5000)
        try:
            await pg.locator('button:has-text("确定"), button:has-text("确认")').last.click(timeout=5000)
            log('  处理了二次确认')
        except Exception:
            pass

        # ④ 等重建
        await pg.wait_for_timeout(9000)
        cur = {}
        for _ in range(20):
            try:
                cur = await pg.evaluate("""() => { try {
                  const fv = window.Json.models.formValues;
                  const cs = fv.category && fv.category.categorySelect;
                  return {catId: cs && cs.id, catName: cs && cs.name};
                } catch (e) { return {}; } }""")
            except Exception:
                cur = {}
            if cur.get('catName') == cat_path[-1]:
                break
            await pg.wait_for_timeout(1500)

        want = cat_path[-1]
        ok = (cur.get('catName') == want)
        log('  当前类目: %s (id=%s)' % (cur.get('catName'), cur.get('catId')))
        return {'status': 'ok' if ok else 'err', 'catId': cur.get('catId'),
                'catName': cur.get('catName'),
                'why': '' if ok else '类目未切到「%s」' % want}
    finally:
        try:
            await pg.close()
        except Exception:
            pass


async def attach_detail_images(ctx, item_id, image_paths, width=750, log=print):
    """给商品挂详情图（按传入顺序纵向拼接）。

    淘宝详情是「图片纵向拼接」，存两份且必须一致：
      desc                  HTML 字符串（<img> 列表）
      descRepublicOfSell    结构化参数（detailParam 里带 imageUrls/height/width）

    图片用素材库现成的 TDS_详情图/*.jpg（250 个品都有），不需要再渲染 HTML。

    注意：
    - descPageCommitParam.userId 是店铺 ID，不能写 0，从当前商品的 formValues 取
    - groupId 每次重新生成，不要复用
    - imageUrls 在 detailParam 里是 //img... 形式（不带 https:）
    """
    from PIL import Image
    import uuid

    paths = [p for p in (image_paths or []) if os.path.exists(p)][:20]
    if not paths:
        return {'status': 'err', 'why': '没有可用图片'}

    # ① 先读当前表单：拿 userId（店铺 ID）和现有 desc 结构
    pg = await ctx.new_page()
    try:
        await pg.goto(PUBLISH_ITEM_URL % item_id, wait_until='domcontentloaded', timeout=90000)
        t0 = time.time()
        while time.time() - t0 < 60:
            try:
                if (await pg.evaluate(PROBE_JS)).get('ready', 0) >= 1:
                    break
            except Exception:
                pass
            await pg.wait_for_timeout(1000)
        await pg.wait_for_timeout(5000)
        base = await pg.evaluate("""() => { try {
          const fv = window.Json.models.formValues;
          const d = fv.descRepublicOfSell || {};
          return {uid: (d.descPageCommitParam && d.descPageCommitParam.userId) || null,
                  hasDesc: !!fv.desc, catId: fv.catId};
        } catch (e) { return {}; } }""")
    finally:
        try:
            await pg.close()
        except Exception:
            pass

    uid = base.get('uid')
    if not uid:
        return {'status': 'err', 'why': '拿不到店铺 userId，无法构造 descPageCommitParam'}
    log('  店铺 userId = %s' % uid)

    # ② 上传图
    ups = []
    for p in paths:
        try:
            url, _pix = await upload_image(ctx, p)
            im = Image.open(p)
            w, h = im.size
            ups.append({'url': url, 'w': w, 'h': h})
            log('  ✓ %s  %dx%d' % (os.path.basename(p), w, h))
        except Exception as e:
            log('  ✗ %s: %s' % (os.path.basename(p), str(e)[:60]))
    if not ups:
        return {'status': 'err', 'why': '全部上传失败'}

    # ③ 组装 params + HTML
    params, htmls = [], []
    for u in ups:
        w, h = u['w'], u['h']
        dh = int(round(h * width / w)) if w else h
        params.append({
            'groupId': 'group' + uuid.uuid4().hex[:14],
            'height': dh,
            'hyperlinks': [], 'imageIds': [],
            'imageUrls': [u['url'].replace('https:', '')],
            'reuseImg': False, 'size': 0, 'skus': [],
            'splitHeight': max(1, dh // 2),
            'width': width,
        })
        htmls.append('<img style="display: block;width: 100.0%%;" src="%s">' % u['url'])

    desc_html = ('<div style="width: %d.0px;height: auto;overflow: hidden;">'
                 '<div style="width: %d.0px;height: auto;overflow: hidden;">%s</div></div>'
                 % (width, width, ''.join(htmls)))

    desc_obj = {'descPageCommitParam': {
        'opt': 0, 'clientType': 1, 'bizSource': 'sell',
        'userId': uid, 'itemId': int(item_id), 'templateId': 0,
        'detailParam': json.dumps({'params': params}, ensure_ascii=False,
                                  separators=(',', ':')),
    }}

    # ④ 提交（desc 和 descRepublicOfSell 一起改）
    r = await edit_item(ctx, item_id,
                        {'desc': desc_html, 'descRepublicOfSell': desc_obj}, log=log)
    r['images'] = len(ups)
    return r


# ══════════ 自愈：把失败挂到已知问题 ══════════
def _fingerprints_of(it):
    """从一条问题里取出所有可用于匹配的指纹串。

    问题库的 symptom 是字典（where / error_text_contains / …），不是列表。
    直接当列表遍历会得到键名（where、error_text_contains…），键名永远不可能
    出现在错误文本里 → 匹配永远失败。这里把真正的值拆成指纹。
    """
    out = []
    for f in (it.get('fingerprints') or []):
        if isinstance(f, str) and f.strip():
            out.append(f.strip())
    sym = it.get('symptom')
    if isinstance(sym, str):
        if sym.strip():
            out.append(sym.strip())
    elif isinstance(sym, dict):
        for k, v in sym.items():
            if not (k.startswith('error_text_contains')
                    or k in ('error_text', 'fingerprint', 'msg_contains')):
                continue
            if isinstance(v, str):
                # 一个字段里可能写了多个候选词（空格/竖线分隔），任一命中即算
                out.extend([x for x in re.split(r'[\s|｜]+', v) if x])
            elif isinstance(v, (list, tuple)):
                # 老条目把候选词写成列表，别跳过了
                out.extend([str(x).strip() for x in v if str(x).strip()])
    return out


def heal_lookup(raw):
    """在 heal/problems.json 里按指纹找匹配问题。返回 (name, advice)。

    advice 可以是 dict（fix 对象）也可以是字符串，调用方自行截断展示。
    """
    p = os.path.join(HEAL_DIR, 'problems.json')
    if not os.path.exists(p):
        return None, None
    try:
        db = json.load(open(p, encoding='utf-8'))
    except Exception:
        return None, None
    probs = db.get('problems') if isinstance(db, dict) else db
    if not probs:
        return None, None

    low = (raw or '').lower()
    if not low:
        return None, None

    for it in probs:
        for fp in _fingerprints_of(it):
            if fp.lower() in low:
                fix = it.get('fix') or {}
                advice = fix.get('note') or fix.get('action') if isinstance(fix, dict) else str(fix)
                return it.get('title') or it.get('id'), advice
    # 品牌不一致这条是字符串匹配容易漏，单独兜
    if '品牌不一致' in (raw or ''):
        return '品牌未真正选中', '品牌是枚举值：必须从下拉点选，见 _经验_1201_淘宝发品HTTP直推.md 第六节'
    return None, None


# ══════════ 批处理驱动 ══════════
async def _open_page(ctx, cat_id, timeout_s=45):
    """异步打开一个发品页，等属性区渲染。返回 (page, itemId, info)。

    info 是 PROBE_JS 的完整输出（含 props / ready / catId / brand / freightTpl /
    hasSku），体检要用这些，所以整份传回去而不是只传 props。
    """
    pg = await ctx.new_page()
    await pg.goto(PUBLISH_URL % cat_id, wait_until='domcontentloaded', timeout=90000)
    t0 = time.time()
    info = {}
    while time.time() - t0 < timeout_s:
        try:
            info = await pg.evaluate(PROBE_JS)
        except Exception:
            info = {}
        if info.get('ready', 0) >= 1:
            break
        await pg.wait_for_timeout(1000)
    return pg, info.get('itemId'), info


async def push_batch(ctx, items, cat_id,
                     prepare_concurrency=2, submit_concurrency=1, gap=1.0,
                     plan=False, log=print, with_video=False, video_concurrency=3):
    """流水线主入口。items: [{code,title,price,qty,img[,video]}]

    with_video=True 时会多跑一段发视频；每项需带 'video' 字段（mp4 路径）。
    视频只是锦上添花，失败只记一笔不阻断发品。
    """
    res = {'ok': [], 'failed': [], 'skipped': [], 'risk': False, 'tpl_ok': False, 'notes': []}

    tpl = load_tpl(cat_id)
    if plan:
        log('[计划] 模板: %s' % (tpl_path(cat_id) if tpl else '缺失'))
        if tpl:
            log('       抓取于 %s，属性键 %s' % (tpl.get('captured_at'), tpl.get('catProp_keys')))
        log('       待处理 %d 个' % len(items))
        for it in items:
            log('         %-16s ¥%-9s 库存%-6s %s%s' % (it['code'], it['price'], it['qty'],
                                                    os.path.basename(it.get('img', '')),
                                                    '   [有视频]' if it.get('video') else ''))
        return res

    # 1. 首开一页：体检模板（能用页面数据现修的先生效）
    pg, first_id, page_info = await _open_page(ctx, cat_id)
    probs, hard_ok = diagnose_tpl(tpl, page_info)
    if probs:
        log('[1] 模板体检（页面：类目 %s / 属性项 %d / 品牌 %s / 运费 %s）'
            % (page_info.get('catId'), page_info.get('propCount', 0),
               (page_info.get('brand') or {}).get('text', '-'),
               page_info.get('freightTpl') or '-'))
        for p in probs:
            log('    %s %s%s' % ('✗' if not p['fixable'] else '○', p['detail'],
                                 '   (可自动修)' if p['fixable'] else ''))
        if any(p['fixable'] for p in probs):
            tpl, fixes = autofix_tpl(tpl, page_info, probs)
            for f in fixes:
                log('    ↳ %s' % f)
            probs, hard_ok = diagnose_tpl(tpl, page_info)      # 修完复检
            left = [p for p in probs if not p['fixable']]
            hard_ok = not left
    else:
        log('[1] 模板体检：通过（类目 %s / 属性项 %d）'
            % (page_info.get('catId'), page_info.get('propCount', 0)))
    res['tpl_ok'] = hard_ok
    res['notes'].append('模板体检: %s' % ('通过' if hard_ok else '存在需重抓的问题'))
    await pg.close()
    if not hard_ok:
        why = '；'.join(p['detail'] for p in probs if not p['fixable']) or '模板不可用'
        for it in items:
            res['skipped'].append(dict(it, why=why))
        return res

    # 2. 传图（低并发 + 间隔 + 缓存；captcha 即熔断）
    sem = asyncio.Semaphore(max(1, prepare_concurrency))
    risk_up = {'hit': False}

    async def _up(it):
        if risk_up['hit']:
            it['url'] = None
            it['why'] = '上传熔断'
            return
        async with sem:
            if risk_up['hit']:
                it['url'] = None
                it['why'] = '上传熔断'
                return
            try:
                url, pix = await upload_image(ctx, it['img'])
                it['url'], it['pix'] = url, pix
                it['name'] = os.path.basename(it['img'])
            except RiskHit as e:
                risk_up['hit'] = True
                it['url'] = None
                it['why'] = '上传风控: %s' % str(e)
                log('    ✗ 上传触发验证码 → 停止传图')
            except Exception as e:
                it['url'] = None
                it['why'] = '传图失败: %s' % str(e)[:60]
            await asyncio.sleep(0.8)      # 传图间隔，避免 nocaptcha

    t = time.time()
    await asyncio.gather(*[_up(it) for it in items])
    log('[2] 传图 %d/%d  %.1fs%s' % (sum(1 for it in items if it.get('url')), len(items),
                                     time.time() - t, '  ★风控' if risk_up['hit'] else ''))

    # 2.5 传视频（可并发：每个 uploadId 独立，互不干扰）
    if with_video:
        vtodo = [it for it in items if it.get('video')]
        if vtodo and AsyncVideoUploader is None:
            res['notes'].append('视频模块不可用，本批不发视频')
            log('[2.5] 视频模块不可用，跳过')
        elif vtodo:
            vup = AsyncVideoUploader(ctx)
            vsem = asyncio.Semaphore(max(1, video_concurrency))
            vrisk = {'hit': False}

            async def _vid(it):
                if vrisk['hit']:
                    it['videoWhy'] = '视频风控熔断'
                    return
                async with vsem:
                    if vrisk['hit']:
                        it['videoWhy'] = '视频风控熔断'
                        return
                    try:
                        cid = await vup.upload(it['video'], verbose=False)
                        if cid:
                            it['videoId'], it['videoCover'] = cid, vup.last_cover
                        else:
                            it['videoWhy'] = 'upload 返回空'
                    except Exception as e:
                        msg = str(e)
                        it['videoWhy'] = '视频失败: %s' % msg[:60]
                        if any(m in msg for m in RISK_MARKS):
                            vrisk['hit'] = True
                    await asyncio.sleep(0.5)

            t = time.time()
            await asyncio.gather(*[_vid(it) for it in vtodo])
            vok = sum(1 for it in vtodo if it.get('videoId'))
            log('[2.5] 传视频 %d/%d  %.1fs%s' % (vok, len(vtodo), time.time() - t,
                                                '  ★风控' if vrisk['hit'] else ''))
            for it in vtodo:
                if not it.get('videoId'):
                    res['notes'].append('%s 无视频: %s' % (it['code'], it.get('videoWhy', '-')))

    # 3. 并发拿 itemId
    todo = [it for it in items if it.get('url')]
    if todo and first_id:
        todo[0]['itemId'] = first_id

    async def _gid(it):
        if it.get('itemId'):
            return
        try:
            p, iid, _info = await _open_page(ctx, cat_id)
            it['itemId'] = iid
            await p.close()
        except Exception as e:
            it['why'] = '拿id失败: %s' % str(e)[:60]

    t = time.time()
    await asyncio.gather(*[_gid(it) for it in todo])
    log('[3] 拿 itemId %d/%d  %.1fs' % (sum(1 for it in items if it.get('itemId')), len(items), time.time() - t))

    # 4. 提交（默认串行 + gap，风控即熔断）
    xsrf, gpf = await get_tokens(ctx)
    if not xsrf or not gpf:
        res['notes'].append('token 缺失（xsrf=%s gpf=%s）→ 检查该店铺 profile 的登录态'
                            % (xsrf[:8] or '-', gpf[:8] or '-'))
        log('[4] token 缺失，停止（不盲试，会拖长风控）')
        return res

    ready = [it for it in items if it.get('itemId') and it.get('url')]
    sem2 = asyncio.Semaphore(max(1, submit_concurrency))
    risk_flag = {'hit': False}

    async def _sub(it):
        if risk_flag['hit']:
            res['skipped'].append(dict(it, why='风控熔断'))
            return
        async with sem2:
            if risk_flag['hit']:
                res['skipped'].append(dict(it, why='风控熔断'))
                return
            r = await submit_one(ctx, tpl, it, xsrf, gpf)
            if r['status'] == 'ok':
                res['ok'].append(dict(it, newId=r.get('newId')))
                log('    ✓ %-16s → %s' % (it['code'], r.get('newId')))
            elif r['status'] == 'risk':
                risk_flag['hit'] = True
                res['failed'].append(dict(it, why='RGV587 风控'))
                res['notes'].append('RGV587 熔断：本批停止。冷却期不要探测，探测会重新计时')
                log('    ✗ %-16s 风控命中 → 整批熔断' % it['code'])
            else:
                name, advice = heal_lookup(r['raw'])
                it2 = dict(it, why=r['raw'][:150])
                if name:
                    it2['heal'] = name
                if advice:
                    it2['advice'] = advice
                res['failed'].append(it2)
                log('    ✗ %-16s %s%s' % (it['code'], r['raw'][:70],
                                          ('  [已知问题] ' + str(name)) if name else ''))
            await asyncio.sleep(gap)

    t = time.time()
    await asyncio.gather(*[_sub(it) for it in ready])
    res['risk'] = risk_flag['hit']
    log('[4] 提交: %d ok / %d failed / %d skipped  %.1fs'
        % (len(res['ok']), len(res['failed']), len(res['skipped']), time.time() - t))

    done = {x.get('code') for x in res['ok'] + res['failed'] + res['skipped']}
    for it in items:
        if it['code'] not in done:
            res['skipped'].append(dict(it, why=it.get('why', '缺图或 id')))
    return res


# ══════════ CLI ══════════
def _cli():
    import argparse
    from playwright.async_api import async_playwright

    ap = argparse.ArgumentParser(description='淘宝发品 HTTP 直推')
    ap.add_argument('--cat', default='', help='类目 ID（--mode new 必填）')
    ap.add_argument('--pool', default='', help='品池 JSON（--mode new 必填）')
    ap.add_argument('--limit', type=int, default=0, help='只跑前 N 个')
    ap.add_argument('--cdp', default='9222', help='CDP 端口')
    ap.add_argument('--plan', action='store_true', help='只体检不提交')
    ap.add_argument('--gap', type=float, default=1.0, help='提交间隔秒（对接人 1201 定：1s）')
    ap.add_argument('--submit-concurrency', type=int, default=1,
                    help='提交并发（实测 5 并发必被 RGV587，建议保持 1）')
    ap.add_argument('--video', action='store_true',
                    help='同步发视频（items 里带 video 字段就传）')
    ap.add_argument('--video-concurrency', type=int, default=3,
                    help='视频上传并发（uploadId 独立，可高并发）')
    ap.add_argument('--video-only', action='store_true',
                    help='只发视频不提交商品（输出 contentId 到 --out）')
    ap.add_argument('--out', default='', help='--video-only 时的结果 json 路径')
    # ── 编辑模式：上传 / 替换 / 删除 / 改字段 ──
    ap.add_argument('--mode', choices=['new', 'edit'], default='new',
                    help='new=新建发品（默认）；edit=改已有商品')
    ap.add_argument('--item', default='',
                    help='--mode edit 要用，商品 ID，多个逗号分隔')
    ap.add_argument('--set-images', default='',
                    help='换主图，本地路径逗号分隔（最多 5 张，整组替换）')
    ap.add_argument('--set-video', default='', help='换视频，本地 mp4 路径')
    ap.add_argument('--set-docs', default='',
                    help='挂技术规格书 PDF，逗号分隔（最多 5 个；上传即生效，不需提交）')
    ap.add_argument('--remove-video', action='store_true', help='删除视频')
    ap.add_argument('--set-price', default='', help='改一口价')
    ap.add_argument('--set-qty', type=int, default=None, help='改库存')
    ap.add_argument('--set-title', default='', help='改标题')
    args = ap.parse_args()

    items = json.load(open(args.pool, encoding='utf-8')) if args.pool else []
    if args.limit:
        items = items[:args.limit]

    # ── 编辑模式：一套入口，按参数决定改哪几项 ──
    if args.mode == 'edit':
        if not args.item:
            ap.error('--mode edit 需要 --item')
        ids = [x.strip() for x in args.item.split(',') if x.strip()]

        async def _edit():
            async with async_playwright() as pw:
                b = await pw.chromium.connect_over_cdp('http://127.0.0.1:' + args.cdp)
                ctx = b.contexts[0]
                out = {}
                for iid in ids:
                    changes = {}

                    # 技术规格书：独立通道，上传即生效，不进 jsonBody
                    if args.set_docs:
                        docs = [p.strip() for p in args.set_docs.split(',') if p.strip()]
                        rd = await attach_docs(ctx, iid, docs)
                        print('  文档挂载: %s' % (rd.get('uploaded') or rd.get('why')))

                    if args.set_images:
                        paths = [p.strip() for p in args.set_images.split(',') if p.strip()]
                        imgs = []
                        for p in paths[:5]:
                            u, pix = await upload_image(ctx, p)
                            imgs.append({'url': u, 'pix': pix, 'name': os.path.basename(p)})
                            print('  上传 %s → %s' % (os.path.basename(p), u[:70]))
                        while len(imgs) < 5:
                            imgs.append({'url': ''})
                        changes['mainImagesGroup'] = {'images': imgs}

                    if args.remove_video:
                        changes['auctionVideos'] = []
                    elif args.set_video:
                        if AsyncVideoUploader is None:
                            print('视频模块不可用')
                            return out
                        upv = AsyncVideoUploader(ctx)
                        cid = await upv.upload(args.set_video, verbose=False)
                        if not cid:
                            print('  视频上传失败，本条跳过')
                            continue
                        print('  contentId = %s' % cid)
                        changes['auctionVideos'] = build_auction_videos(cid, upv.last_cover)

                    if args.set_price:
                        changes['price'] = str(args.set_price)
                    if args.set_qty is not None:
                        changes['quantity'] = int(args.set_qty)
                    if args.set_title:
                        changes['title'] = args.set_title

                    if not changes:
                        print('%s 无表单字段要改（若仅挂文档，已完成）' % iid)
                        out[iid] = {'status': 'ok', 'why': 'only-docs'}
                        continue

                    r = await edit_item(ctx, iid, changes)
                    out[iid] = r
                    print('%s → %s %s' % (iid, r['status'],
                                          r.get('why') or r.get('heal') or ''))
                return out

        res_e = asyncio.run(_edit())
        okn = sum(1 for v in res_e.values() if v['status'] == 'ok')
        print('\n编辑完成：%d/%d' % (okn, len(res_e)))
        return 0 if okn == len(res_e) else 1

    # ── 只用视频这一段（给已上架商品补视频，不碰发品额度）──
    if args.video_only:
        if not args.pool:
            ap.error('--video-only 需要 --pool')
        if AsyncVideoUploader is None:
            print('视频模块不可用')
            return 1

        async def _vonly():
            async with async_playwright() as pw:
                b = await pw.chromium.connect_over_cdp('http://127.0.0.1:' + args.cdp)
                ctx = b.contexts[0]
                up = AsyncVideoUploader(ctx)
                out = {}
                todo = [it for it in items if it.get('video')]
                for i, it in enumerate(todo, 1):
                    key = it.get('code') or os.path.basename(it['video'])
                    print('\n=== [%d/%d] %s ===' % (i, len(todo), key), flush=True)
                    try:
                        cid = await up.upload(it['video'], verbose=True)
                    except Exception as e:
                        print('  ✗ 异常 %s' % str(e)[:80], flush=True)
                        cid = None
                    out[key] = {'contentId': cid, 'cover': up.last_cover, 'video': it['video']}
                return out

        res_v = asyncio.run(_vonly())
        okv = sum(1 for v in res_v.values() if v['contentId'])
        print('\n视频完成：%d/%d' % (okv, len(res_v)))
        if args.out:
            json.dump(res_v, open(args.out, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
            print('写入 %s' % args.out)
        return 0 if okv == len(res_v) else 1

    async def _run():
        if not args.cat or not args.pool:
            ap.error('--mode new 需要 --cat 和 --pool')
        async with async_playwright() as pw:
            b = await pw.chromium.connect_over_cdp('http://127.0.0.1:' + args.cdp)
            ctx = b.contexts[0]
            r = await push_batch(ctx, items, args.cat, plan=args.plan,
                                 gap=args.gap, submit_concurrency=args.submit_concurrency,
                                 with_video=args.video,
                                 video_concurrency=args.video_concurrency)
            print('\n结果: ok=%d failed=%d skipped=%d risk=%s'
                  % (len(r['ok']), len(r['failed']), len(r['skipped']), r['risk']))
            for n in r['notes']:
                print('  注:', n)
            for f in r['failed'][:10]:
                print('  失败 %-16s %s%s' % (f['code'], f.get('why', '')[:70],
                                             ('  → ' + str(f.get('advice'))[:60]) if f.get('advice') else ''))

    asyncio.run(_run())


if __name__ == '__main__':
    _cli()
