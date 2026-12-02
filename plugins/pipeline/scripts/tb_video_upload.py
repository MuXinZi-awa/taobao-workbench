# -*- coding: utf-8 -*-
"""
淘宝视频上传（纯 HTTP）—— 2026-12-03 实测打通

链路：init → PUT OSS → complete → cover.gen → publish
输出：contentId（= 提交报文里的 auctionVideos[0].videoInfo.videoId）

四个必须遵守的点（踩出来的）：
  1. init 的字段名是 localFileName，不是 fileName；少了它返回的 OSS URL 不带扩展名
  2. PUT 到 OSS 时不能带任何 header（Content-Type 会被算进 StringToSign）
  3. complete 的 partList 是双层 JSON 编码：[json.dumps({partNumber, md5})]
  4. publish 用 request + params（都是字符串化 JSON），fileId 取 complete 的返回

依赖：playwright（连 CDP 取 cookie）、node（发 PUT，见 _put_oss.js）
"""
import json, time, hashlib, os, urllib.parse, subprocess, tempfile

APPKEY = '12574478'
SDK = '0.6.0-beta.12'
BIZ = 's_upload_tbs_vsucai'
REF = 'https://sucai.wangpu.taobao.com/'

_HERE = os.path.dirname(os.path.abspath(__file__))
_PUT_JS = os.path.join(_HERE, '_put_oss.js')


def _parse(txt):
    t = (txt or '').lstrip()
    if t.startswith('mtopjsonp'):
        t = t[t.rindex('(') + 1: t.rindex(')')]
    try:
        return json.loads(t)
    except Exception:
        return {'raw': t[:300]}


def _cookies(ctx):
    """取 .taobao.com 域的 cookie（同名 cookie 在多个域都有，别被覆盖）"""
    allc = ctx.cookies()
    tok, ck = '', {}
    for c in allc:
        if c['name'] == '_m_h5_tk' and c['domain'] == '.taobao.com':
            tok = c['value']
        elif c['domain'] == '.taobao.com':
            ck[c['name']] = c['value']
    return tok, ck


class VideoUploader:
    """用法：
        with sync_playwright() as pw:
            b = pw.chromium.connect_over_cdp('http://127.0.0.1:9228')
            up = VideoUploader(b.contexts[0])
            cid = up.upload(path_to_mp4)
    """

    def __init__(self, ctx):
        self.ctx = ctx
        self.last_oss = ''
        self.last_cover = ''
        self.last_file_id = ''
        tok, ck = _cookies(ctx)
        self.token = tok.split('_')[0]
        self.cookie = '; '.join('%s=%s' % (k, v) for k, v in ck.items()) + '; _m_h5_tk=' + tok
        self.h = {'Cookie': self.cookie, 'Referer': REF}

    def _mtop(self, api, data, ver='1.0'):
        t = str(int(time.time() * 1000))
        dj = json.dumps(data, separators=(',', ':'), ensure_ascii=False)
        sign = hashlib.md5(('%s&%s&%s&%s' % (self.token, t, APPKEY, dj)).encode()).hexdigest()
        qs = urllib.parse.urlencode({
            'jsv': '2.7.4', 'appKey': APPKEY, 't': t, 'sign': sign, 'api': api, 'v': ver,
            'type': 'jsonp', 'preventFallback': 'true', 'dataType': 'jsonp',
            'callback': 'mtopjsonp1', 'data': dj}, quote_via=urllib.parse.quote)
        r = self.ctx.request.get(
            'https://h5api.m.taobao.com/h5/%s/%s/?%s' % (api, ver, qs), headers=self.h)
        return _parse(r.text())

    def _put_oss(self, url, body):
        """用 node 发 PUT，不带任何 header"""
        with tempfile.NamedTemporaryFile('wb', suffix='.mp4', delete=False) as f:
            f.write(body)
            tmp = f.name
        job = {'url': url, 'video': tmp}
        jf = tmp + '.json'
        json.dump(job, open(jf, 'w', encoding='utf-8'))
        try:
            p = subprocess.run(['node', _PUT_JS, jf], capture_output=True, text=True, timeout=180)
            return 'RESULT 200' in (p.stdout or '')
        finally:
            for x in (tmp, jf):
                try:
                    os.unlink(x)
                except OSError:
                    pass

    def upload(self, video_path, cover=True, verbose=True):
        """上传一个视频，返回 contentId；失败返回 None。"""
        fname = os.path.basename(video_path)
        body = open(video_path, 'rb').read()
        fsize = len(body)
        md5hex = hashlib.md5(body).hexdigest().upper()

        def log(*a):
            if verbose:
                print(*a, flush=True)

        # ① init（localFileName 是关键）
        r1 = self._mtop('mtop.video.upload.init.taobao', {
            'bizCode': BIZ, 'localFileName': fname, 'fileSize': fsize, 'mimeType': 'video/mp4'})
        m = (r1.get('data') or {}).get('model') or {}
        url = (m.get('uploadUrlList') or [{}])[0].get('url', '')
        uid = m.get('uploadId')
        if not url:
            log('  [1] init 失败: %s' % r1.get('ret'))
            return None
        log('  [1] init ok  uploadId=%s' % uid)

        # ② PUT（无 header）
        if not self._put_oss(url, body):
            log('  [2] PUT 失败')
            return None
        log('  [2] PUT ok')

        # ③ complete（partList 双层编码）
        part_list = json.dumps([json.dumps({'partNumber': 1, 'md5': md5hex})])
        r3 = self._mtop('mtop.video.upload.complete.taobao', {
            'bizCode': BIZ, 'uploadId': uid, 'partList': part_list,
            'netSpeed': 500, 'sdkVersion': SDK})
        cm = (r3.get('data') or {}).get('model') or {}
        oss = cm.get('ossUrl', '')
        fid = cm.get('fileId') or ''
        self.last_oss = oss
        self.last_file_id = fid
        if not fid:
            log('  [3] complete 失败: %s' % r3.get('ret'))
            return None
        log('  [3] complete ok  fileId=%s' % fid)

        # ④ 封面（可选）
        cover_url = ''
        if cover:
            rc = self._mtop('mtop.taobao.qn.copilot.quick.video.cover.gen', {
                'fileId': fid, 'bizType': 'qn', 'funcType': 'video_cover_gen',
                'ossUrl': oss, 'sdkVersion': SDK})
            task_id = (((rc.get('data') or {}).get('result') or {}).get('task') or {}).get('id')
            if task_id:
                time.sleep(3)
                rq = self._mtop('mtop.taobao.qn.copilot.quick.video.cover.gen.query', {
                    'taskId': task_id, 'bizType': 'qn', 'funcType': 'video_cover_gen',
                    'sdkVersion': SDK})
                cover_url = (rq.get('data') or {}).get('result') or ''
            log('  [4] cover: %s' % (str(cover_url)[:90] if cover_url else '(无)'))
        self.last_cover = cover_url

        # ⑤ publish（request + params 都是字符串化 JSON）
        media = [{'fileId': fid, 'title': fname, 'mediaType': 'video'}]
        if cover_url:
            media.append({'height': 720, 'url': cover_url, 'width': 720, 'mediaType': 'cover'})
        req_obj = {
            'triggerName': 'submit', 'formName': 'tb_seller_vsucai_publish', 'from': 'sucai_video',
            'serverData': {'__native_uuid__': int(time.time() * 1000)},
            'data': {'userRole': 'seller', 'publishType': 'video', 'title': fname,
                     'media': media, 'item': []},
        }
        params_obj = {'ugc_scene': 'pcWe', 'umi_pub_session': int(time.time() * 1000)}
        r4 = self._mtop('mtop.taobao.seller.content.video.publish', {
            'request': json.dumps(req_obj, ensure_ascii=False, separators=(',', ':')),
            'params': json.dumps(params_obj, ensure_ascii=False, separators=(',', ':')),
        })
        d4 = r4.get('data') or {}
        cid = d4.get('contentId')
        if cid:
            log('  [5] publish ok  contentId=%s' % cid)
            return str(cid)
        log('  [5] publish 失败: %s' % r4.get('ret'))
        return None


__all__ = ['VideoUploader']
