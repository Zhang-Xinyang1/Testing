#!/usr/bin/env python3
"""Build a production ZIP from an explicit Git commit, without deployment state."""
import argparse
from hashlib import sha256
from html.parser import HTMLParser
from io import BytesIO
import json
from pathlib import Path, PurePosixPath
import subprocess
from urllib.parse import unquote, urlsplit
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
RUNTIME_FILES = {
    'run.py', 'deploy.py', 'launcher.py', '一键启动.py', '停止服务.py', '重启服务.py', 'requirements.txt',
    'deployment/manage.py', 'tools/build_data.py', 'config/route_patterns.json',
}
GUIDE = 'docs/technical/production-deploy.md'


def allowed(name):
    path = PurePosixPath(name)
    return (name in RUNTIME_FILES or (path.parent.name == 'backend' and path.suffix == '.py')
            or (path.parts[0] == 'frontend' and name != 'frontend/assets/data.js'
                and path.suffix in {'.html', '.js', '.css', '.png', '.svg', '.ico'}))


def check_assets(html, members):
    class PageAssets(HTMLParser):
        def handle_starttag(self, tag, values):
            attr = {'script': 'src', 'link': 'href'}.get(tag)
            url = dict(values).get(attr)
            if not url:
                return
            asset = urlsplit(url)
            if not asset.scheme and not asset.netloc and asset.path:
                name = 'Testing/frontend/' + unquote(asset.path).lstrip('/')
                if name not in members:
                    raise ValueError('上机首页缺少本机资源：' + name)

    PageAssets().feed(html.decode('utf-8'))


def build(ref, destination):
    head = subprocess.check_output(
        ['git', 'rev-parse', '--verify', '--end-of-options', ref + '^{commit}'], cwd=ROOT, text=True).strip()
    snapshot = subprocess.check_output(['git', 'archive', '--format=zip', head], cwd=ROOT)
    target = destination or ROOT / '.artifacts' / ('XMC-Testing-Production-' + head[:7] + '.zip')
    target.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(BytesIO(snapshot)) as source, ZipFile(target, 'w', compression=ZIP_DEFLATED) as release:
        release.comment = head.encode('ascii')
        config = json.loads(source.read('config/config.json'))
        input_settings = config['dataSource']
        initial = {
            'dataSource': {'type': 'excel', 'path': '', 'month': '', 'headerRow': input_settings['headerRow'],
                           'sheetMap': {k: input_settings['sheetMap'][k] for k in ('mps', 'eqp', 'cards', 'flow')}},
            'fieldMap': config['fieldMap'],
            'server': {'host': '127.0.0.1', 'port': 8080}, 'scheduling': {'borrowTwoWaferGrace': True},
        }
        release.writestr(ZipInfo('Testing/config/production-defaults.json', source.getinfo('config/config.json').date_time),
                         json.dumps(initial, ensure_ascii=False, indent=2) + '\n', compress_type=ZIP_DEFLATED)
        release.writestr(ZipInfo('Testing/backend/production-build.json', source.getinfo('config/config.json').date_time),
                         json.dumps({'commit': head}) + '\n', compress_type=ZIP_DEFLATED)
        index_html = None
        for member in source.infolist():
            if member.is_dir() or not allowed(member.filename):
                continue
            data = source.read(member)
            if member.filename == 'frontend/index.html':
                data = data.replace(b'<script src="assets/data.js"></script>', b'')
                if b'assets/data.js' in data:
                    raise ValueError('上机首页仍引用静态算例')
                index_html = data
            release.writestr(ZipInfo('Testing/' + member.filename, member.date_time), data, compress_type=ZIP_DEFLATED)
        check_assets(index_html, set(release.namelist()))
        release.writestr(ZipInfo('Testing/上机说明.md', source.getinfo(GUIDE).date_time), source.read(GUIDE),
                         compress_type=ZIP_DEFLATED)
    return target.resolve(), head


def main():
    parser = argparse.ArgumentParser(description='从 Git 提交打包现场部署文件')
    parser.add_argument('--ref', default='HEAD')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    path, head = build(args.ref, args.output)
    print(f'{path}\nCommit {head}\nSHA256 {sha256(path.read_bytes()).hexdigest()}')


if __name__ == '__main__':
    main()
