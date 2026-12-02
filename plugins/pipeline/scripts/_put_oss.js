// OSS PUT：必须不带任何 header（Content-Type 会被算进 StringToSign 导致 403）
const fs = require('fs');
const https = require('https');
const http = require('http');

const job = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const body = fs.readFileSync(job.video);

function put(urlStr, headers, label) {
    return new Promise((resolve) => {
        const isHttps = urlStr.startsWith('https:');
        const scheme = isHttps ? https : http;
        const rest = urlStr.slice(urlStr.indexOf('://') + 3);
        const slash = rest.indexOf('/');
        const host = rest.slice(0, slash);
        const reqPath = rest.slice(slash);         // 原样，不 encode/decode
        const hostname = host.split(':')[0];
        const port = host.includes(':') ? Number(host.split(':')[1]) : (isHttps ? 443 : 80);
        const req = scheme.request({ method: 'PUT', hostname, port, path: reqPath, headers }, (res) => {
            let d = '';
            res.on('data', (c) => (d += c));
            res.on('end', () => {
                console.log(`[${label}] HTTP ${res.statusCode} ${d.slice(0, 120).replace(/\n/g, ' ')}`);
                resolve(res.statusCode);
            });
        });
        req.on('error', (e) => { console.log(`[${label}] ERR ${e.message}`); resolve(-1); });
        req.write(body);
        req.end();
    });
}

(async () => {
    let st = await put(job.url, {}, 'A');
    if (st !== 200) st = await put(job.url.replace(/^http:/, 'https:'), {}, 'B');
    console.log('RESULT', st);
})();
