# -*- coding: utf-8 -*-
"""
淘宝视频上传（纯 HTTP）—— 2026-12-02 实测打通

链路：init → PUT OSS → complete → cover.gen → publish
输出：contentId（= 提交报文里的 auctionVideos[0].videoInfo.videoId）

四个必须遵守的点（踩出来的）：
  1. init 的字段名是 localFileName，不是 fileName；写成 fileName 也返回 SUCCESS，
     但拿到的 OSS URL 不带 .mp4 扩展名，后续 PUT 必然 SignatureDoesNotMatch
  2. PUT 到 OSS 时不能带任何 header（Content-Type 会被算进 StringToSign），
     且不能用 playwright 的 request（会归一化路径），必须 node 原生 http
  3. complete 的 partList 是双层 JSON 编码：[json.dumps({partNumber, md5})]，md5 大写
  4. publish 用 request + params（都是字符串化 JSON），且不传 bizCode；
     fileId 取 complete 的返回，不是 init 的

两种用法（同一份核心，两个 IO 壳）：
    同步：  up = VideoUploader(ctx)            # sync playwright 的 context
            cid = up.upload('x.mp4')

    异步：  up = AsyncVideoUploader(ctx)       # async playwright 的 context
            cid = await up.upload('x.mp4')

    命令行（不需要写代码）：
            python tb_video_upload.py --cdp 9228 --file x.mp4
            python tb_video_upload.py --cdp 9228 --dir <素材目录> --out ids.json

依赖：playwright（连 CDP 取 cookie）、node（发 PUT，见 _put_oss.js）
"""
import json, time, hashlib, os, urllib.parse, subprocess, tempfile, asyncio

APPKEY = '12574478'
SDK = '0.6.0-beta.12'
BIZ = 's_upload_tbs_vsucai'
REF = 'https://sucai.wangpu.taobao.com/'
MTOP_BASE = 'https://h5api.m.taobao.com/h5/%s/%s/'

_HERE = os.path.dirname(os.path.abspath(__file__))
_PUT_JS = os.path.join(_HERE, '_put_oss.js')


# ══════════════════════ 纯逻辑核心（无 IO，可单测）══════════════════════

def parse_mtop(txt):
    """剥 jsonp 外壳后解析。"""
    t = (txt or '').lstrip()
    if t.startswith('mtopjsonp'):
        try:
            t = t[t.rindex('(') + 1: t.rindex(')')]
        except ValueError:
            return {'raw': t[:300]}
    try:
        return json.loads(t)
    except Exception:
        return {'raw': t[:300]}


def sign_url(api, data, token, ver='1.0', t=None):
    """构造一条带签名的 MTOP GET URL（纯函数，方便单测）。"""
    t = t or str(int(time.time() * 1000))
    dj = json.dumps(data, separators=(',', ':'), ensure_ascii=False)
    sign = hashlib.md5(('%s&%s&%s&%s' % (token, t, APPKEY, dj)).encode()).hexdigest()
    qs = urllib.parse.urlencode({
        'jsv': '2.7.4', 'appKey': APPKEY, 't': t, 'sign': sign, 'api': api, 'v': ver,
        'type': 'jsonp', 'preventFallback': 'true', 'dataType': 'jsonp',
        'callback': 'mtopjsonp1', 'data': dj}, quote_via=urllib.parse.quote)
    return MTOP_BASE % (api, ver) + '?' + qs


def init_data(fname, fsize, mime='video/mp4'):
    """★ localFileName 而不是 fileName，写错就拿不到带 .mp4 的 URL。"""
    return {'bizCode': BIZ, 'localFileName': fname, 'fileSize': fsize, 'mimeType': mime}


def complete_data(upload_id, md5_upper):
    """★ 双层编码，md5 大写。"""
    part_list = json.dumps([json.dumps({'partNumber': 1, 'md5': md5_upper})])
    return {'bizCode': BIZ, 'uploadId': upload_id, 'partList': part_list,
            'netSpeed': 500, 'sdkVersion': SDK}


def publish_data(file_id, fname, cover_url=''):
    """★ 不传 bizCode；request/params 都是字符串。"""
    media = [{'fileId': file_id, 'title': fname, 'mediaType': 'video'}]
    if cover_url:
        media.append({'height': 720, 'url': cover_url, 'width': 720, 'mediaType': 'cover'})
    now = int(time.time() * 1000)
    req = {
        'triggerName': 'submit', 'formName': 'tb_seller_vsucai_publish', 'from': 'sucai_video',
        'serverData': {'__native_uuid__': now},
        'data': {'userRole': 'seller', 'publishType': 'video', 'title': fname,
                 'media': media, 'item': []},
    }
    params = {'ugc_scene': 'pcWe', 'umi_pub_session': now}
    return {'request': json.dumps(req, ensure_ascii=False, separators=(',', ':')),
            'params': json.dumps(params, ensure_ascii=False, separators=(',', ':'))}


def build_auction_videos(content_id, cover_url='', video_url='', duration=12):
    """把 contentId 变成 submit.htm 要的 auctionVideos 结构。
    videoUrl 留空没关系，服务端会自己重算成 cloud.video.taobao.com 的播放地址。"""
    return [{
        'videoInfo': {
            'mainPicUrl': cover_url or '',
            'videoId': int(content_id),
            'sceneCode': 'auctionVideos', 'sceneName': 'auctionVideos',
            'width': 720, 'height': 720,
            'videoUrl': video_url or '',
            'duration': duration,
        },
        'videoType': '宝贝讲解',        # ★ 有元素时必填，缺了报 CHK_VIDEO_TYPE_MUST_REQUIRED_ERROR
        'videoTypeName': '宝贝讲解',
        'sceneCode': 'auctionVideos', 'sceneName': 'auctionVideos',
    }]


def cookies_for_taobao(ctx_cookies):
    """从 cookie 列表里挑 .taobao.com 域的（同名 cookie 多个域都有，别被覆盖）。"""
    tok, ck = '', {}
    for c in ctx_cookies:
        if c['domain'] == '.taobao.com':
            if c['name'] == '_m_h5_tk':
                tok = c['value']
            else:
                ck[c['name']] = c['value']
    return tok, ck


def _put_oss_sync(url, body):
    """PUT 到 OSS：必须 node 原生发，且不带任何 header。"""
    tmp = None
    jf = None
    try:
        with tempfile.NamedTemporaryFile('wb', suffix='.mp4', delete=False) as f:
            f.write(body)
            tmp = f.name
        jf = tmp + '.json'
        json.dump({'url': url, 'video': tmp}, open(jf, 'w', encoding='utf-8'))
        p = subprocess.run(['node', _PUT_JS, jf], capture_output=True, text=True, timeout=180)
        return 'RESULT 200' in (p.stdout or '')
    except Exception:
        return False
    finally:
        for x in (tmp, jf):
            if x:
                try:
                    os.unlink(x)
                except OSError:
                    pass


# ══════════════════════ 同步壳 ══════════════════════

class VideoUploader:
    """同步版。用法：
        with sync_playwright() as pw:
            b = pw.chromium.connect_over_cdp('http://127.0.0.1:9222')
            up = VideoUploader(b.contexts[0])
            cid = up.upload('x.mp4')        # → '3438381454435459' 或 None
    """

    def __init__(self, ctx):
        self.ctx = ctx
        self.last_oss = ''
        self.last_cover = ''
        self.last_file_id = ''
        tok, ck = cookies_for_taobao(ctx.cookies())
        self.token = tok.split('_')[0]
        self.h = {'Cookie': '; '.join('%s=%s' % (k, v) for k, v in ck.items())
                  + '; _m_h5_tk=' + tok, 'Referer': REF}

    def _mtop(self, api, data):
        r = self.ctx.request.get(sign_url(api, data, self.token), headers=self.h)
        return parse_mtop(r.text())

    def upload(self, video_path, cover=True, verbose=True):
        return self._run(video_path, cover, verbose)

    def _run(self, video_path, cover, verbose):
        def log(*a):
            if verbose:
                print(*a, flush=True)

        # ① init
        body = open(video_path, 'rb').read()
        fname, fsize = os.path.basename(video_path), len(body)
        md5hex = hashlib.md5(body).hexdigest().upper()

        r1 = self._mtop('mtop.video.upload.init.taobao', init_data(fname, fsize))
        m = (r1.get('data') or {}).get('model') or {}
        url = (m.get('uploadUrlList') or [{}])[0].get('url', '')
        uid = m.get('uploadId')
        if not url:
            log('  [1] init 失败: %s' % r1.get('ret'))
            return None
        log('  [1] init ok  uploadId=%s' % uid)

        # ② PUT
        if not _put_oss_sync(url, body):
            log('  [2] PUT 失败: %s' % (url[:80] or '-'))
            return None
        log('  [2] PUT ok')

        return self._finish(fname, uid, md5hex, cover, log)

    def _finish(self, fname, uid, md5hex, cover, log):
        # ③ complete
        r3 = self._mtop('mtop.video.upload.complete.taobao', complete_data(uid, md5hex))
        cm = (r3.get('data') or {}).get('model') or {}
        oss, fid = cm.get('ossUrl', ''), cm.get('fileId') or ''
        self.last_oss, self.last_file_id = oss, fid
        if not fid:
            log('  [3] complete 失败: %s' % r3.get('ret'))
            return None
        log('  [3] complete ok  fileId=%s' % fid)

        # ④ 封面
        cover_url = ''
        if cover:
            cover_url = self._gen_cover(fid, oss, log)
        self.last_cover = cover_url

        # ⑤ publish
        r4 = self._mtop('mtop.taobao.seller.content.video.publish',
                        publish_data(fid, fname, cover_url))
        cid = (r4.get('data') or {}).get('contentId')
        if cid:
            log('  [5] publish ok  contentId=%s' % cid)
            return str(cid)
        log('  [5] publish 失败: %s' % r4.get('ret'))
        return None

    def _gen_cover(self, fid, oss, log):
        try:
            rc = self._mtop('mtop.taobao.qn.copilot.quick.video.cover.gen', {
                'fileId': fid, 'bizType': 'qn', 'funcType': 'video_cover_gen',
                'ossUrl': oss, 'sdkVersion': SDK})
            task_id = (((rc.get('data') or {}).get('result') or {}).get('task') or {}).get('id')
            if not task_id:
                log('  [4] cover: (无任务)')
                return ''
            time.sleep(3)
            rq = self._mtop('mtop.taobao.qn.copilot.quick.video.cover.gen.query', {
                'taskId': task_id, 'bizType': 'qn', 'funcType': 'video_cover_gen',
                'sdkVersion': SDK})
            u = (rq.get('data') or {}).get('result') or ''
            log('  [4] cover: %s' % (str(u)[:90] if u else '(无)'))
            return u if isinstance(u, str) else ''
        except Exception as e:
            log('  [4] cover 异常(不阻断): %s' % str(e)[:60])
            return ''


# ══════════════════════ 异步壳（给 cat_push 用）══════════════════════

class AsyncVideoUploader:
    """异步版。用法：
        up = AsyncVideoUploader(ctx)        # async playwright 的 context
        cid = await up.upload('x.mp4')
    """

    def __init__(self, ctx):
        self.ctx = ctx
        self.last_oss = ''
        self.last_cover = ''
        self.last_file_id = ''

    async def _prepare(self):
        tok, ck = cookies_for_taobao(await self.ctx.cookies())
        self.token = tok.split('_')[0]
        self.h = {'Cookie': '; '.join('%s=%s' % (k, v) for k, v in ck.items())
                  + '; _m_h5_tk=' + tok}

    async def _mtop(self, api, data):
        if not getattr(self, 'token', ''):
            await self._prepare()
        r = await self.ctx.request.get(sign_url(api, data, self.token), headers=self.h)
        return parse_mtop(await r.text())

    async def upload(self, video_path, cover=True, verbose=True):
        def log(*a):
            if verbose:
                print(*a, flush=True)

        body = open(video_path, 'rb').read()
        fname, fsize = os.path.basename(video_path), len(body)
        md5hex = hashlib.md5(body).hexdigest().upper()

        # ① init
        r1 = await self._mtop('mtop.video.upload.init.taobao', init_data(fname, fsize))
        m = (r1.get('data') or {}).get('model') or {}
        url = (m.get('uploadUrlList') or [{}])[0].get('url', '')
        uid = m.get('uploadId')
        if not url:
            log('  [1] init 失败: %s' % r1.get('ret'))
            return None
        log('  [1] init ok  uploadId=%s' % uid)

        # ② PUT（subprocess 阻塞几秒，放线程池别卡事件循环）
        ok = await asyncio.to_thread(_put_oss_sync, url, body)
        if not ok:
            log('  [2] PUT 失败')
            return None
        log('  [2] PUT ok')

        # ③ complete
        r3 = await self._mtop('mtop.video.upload.complete.taobao', complete_data(uid, md5hex))
        cm = (r3.get('data') or {}).get('model') or {}
        oss, fid = cm.get('ossUrl', ''), cm.get('fileId') or ''
        self.last_oss, self.last_file_id = oss, fid
        if not fid:
            log('  [3] complete 失败: %s' % r3.get('ret'))
            return None
        log('  [3] complete ok  fileId=%s' % fid)

        # ④ 封面（失败不阻断）
        cover_url = ''
        if cover:
            try:
                rc = await self._mtop('mtop.taobao.qn.copilot.quick.video.cover.gen', {
                    'fileId': fid, 'bizType': 'qn', 'funcType': 'video_cover_gen',
                    'ossUrl': oss, 'sdkVersion': SDK})
                task_id = (((rc.get('data') or {}).get('result') or {}).get('task') or {}).get('id')
                if task_id:
                    await asyncio.sleep(3)
                    rq = await self._mtop('mtop.taobao.qn.copilot.quick.video.cover.gen.query', {
                        'taskId': task_id, 'bizType': 'qn', 'funcType': 'video_cover_gen',
                        'sdkVersion': SDK})
                    u = (rq.get('data') or {}).get('result') or ''
                    cover_url = u if isinstance(u, str) else ''
                log('  [4] cover: %s' % (cover_url[:90] if cover_url else '(无)'))
            except Exception as e:
                log('  [4] cover 异常(不阻断): %s' % str(e)[:60])
        self.last_cover = cover_url

        # ⑤ publish
        r4 = await self._mtop('mtop.taobao.seller.content.video.publish',
                              publish_data(fid, fname, cover_url))
        cid = (r4.get('data') or {}).get('contentId')
        if cid:
            log('  [5] publish ok  contentId=%s' % cid)
            return str(cid)
        log('  [5] publish 失败: %s' % r4.get('ret'))
        return None


# ══════════════════════ CLI：单独跑，不需要写代码 ══════════════════════

def _cli():
    import argparse
    ap = argparse.ArgumentParser(description='淘宝视频上传（纯 HTTP），输出 contentId')
    ap.add_argument('--cdp', default='9222', help='CDP 端口')
    ap.add_argument('--file', help='单个视频文件')
    ap.add_argument('--dir', help='素材目录（递归找 *.mp4，每个子目录取一个）')
    ap.add_argument('--out', default='', help='结果写入这个 json')
    ap.add_argument('--no-cover', action='store_true', help='不生成封面')
    ap.add_argument('--gap', type=float, default=2.0, help='多个文件时的间隔秒')
    args = ap.parse_args()

    from playwright.sync_api import sync_playwright

    files = []
    if args.file:
        files = [args.file]
    elif args.dir:
        for root, _, fs in os.walk(args.dir):
            mp4 = [f for f in fs if f.lower().endswith('.mp4')]
            if mp4:
                files.append(os.path.join(root, sorted(mp4)[0]))
    if not files:
        ap.error('要给 --file 或 --dir')

    with sync_playwright() as pw:
        b = pw.chromium.connect_over_cdp('http://127.0.0.1:%s' % args.cdp)
        up = VideoUploader(b.contexts[0])
        out = {}
        for i, f in enumerate(files, 1):
            print('\n=== [%d/%d] %s ===' % (i, len(files), os.path.basename(f)), flush=True)
            cid = up.upload(f, cover=not args.no_cover)
            out[f] = {'contentId': cid, 'cover': up.last_cover, 'oss': up.last_oss}
            print('  → %s' % (cid or '失败'), flush=True)
            if i < len(files):
                time.sleep(args.gap)

    okn = sum(1 for v in out.values() if v['contentId'])
    print('\n完成：%d/%d' % (okn, len(files)))
    if args.out:
        json.dump(out, open(args.out, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
        print('写入 %s' % args.out)
    return 0 if okn == len(files) else 1


__all__ = ['VideoUploader', 'AsyncVideoUploader',
           'build_auction_videos', 'parse_mtop', 'sign_url',
           'init_data', 'complete_data', 'publish_data', 'cookies_for_taobao']

if __name__ == '__main__':
    raise SystemExit(_cli())
