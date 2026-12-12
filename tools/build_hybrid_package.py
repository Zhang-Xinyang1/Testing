#!/usr/bin/env python3
"""Rebuild the offline CP Excel release from the verified r2 runtime and local solver sources."""
import argparse
from datetime import datetime
from hashlib import file_digest
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
BASE_SHA256 = '95e73e3eb8abe9d60a7db224f9c34c21fbc30b7124b750caa4648b273269f208'
BASE_FOLDER = 'XMC-CP-20261203-1900-Excel-r2'
FOLDER = 'XMC-CP-20261212-Excel-r3'
ARCHIVE = 'XMC-CP-20261212-Excel生产版-r3-Windows-x64.zip'
VERSION = 'xmc-cp-hybrid-20261212-r3'
SOURCES = ('backend/exact_campaign_hint.py', 'backend/exact_hybrid.py', 'tools/hybrid_schedule.py')


def checksum(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def update_launchers(folder):
    # The pinned r2 build contains the production-only Excel field aliases and picker.
    cmd = folder / 'run-cp.cmd'
    launch = cmd.read_text(encoding='utf-8').replace(
        'exact_schedule.py" "%~1" --generate-campaign-hint --campaign-profile directional-continuity '
        '--campaign-decodes 1 --mode fixed-order --workers 1', 'hybrid_schedule.py" "%~1"')
    if launch.count('hybrid_schedule.py') != 2:
        raise ValueError('Unexpected JSON launcher in the base package')
    cmd.write_text(launch, encoding='utf-8', newline='\r\n')

    excel = folder / 'tools/production_excel_run.py'
    script = excel.read_text(encoding='utf-8')
    start = script.index("str(ROOT/'tools/exact_schedule.py')")
    end = script.index("'--wall-seconds'", start)
    script = (script[:start] + "str(ROOT/'tools/hybrid_schedule.py'),str(source),\n"
              + ' ' * 35 + script[end:])
    script = script.replace(
        "summary=(f'工作簿",
        f"summary=('算法版本　{VERSION}\\n'\n"
        "                 f'入选方案编号　{record[\"hybridSearch\"][\"selected\"]}\\n'\n"
        "                 f'{\"完整模型在给定取消状态下已证明五项评分最优。\" if record.get(\"optimal\") else \"在已校验候选中择优，未证明全局最优。\"}\\n'\n"
        "                 f'工作簿")
    excel.write_text(script, encoding='utf-8', newline='\n')

    verify = folder / 'tools/check_runtime.py'
    check = verify.read_text(encoding='utf-8').replace('from exact_scheduler import solve_exact',
                                                        'from exact_scheduler import solve_exact\nimport exact_hybrid')
    verify.write_text(check, encoding='utf-8', newline='\n')

    guide = folder / '使用说明.txt'
    text = guide.read_text(encoding='utf-8-sig')
    text = text[:text.index('算法版本')] + f'算法版本 {VERSION}\n交付版本 excel-prod.3' + text.split('excel-prod.2', 1)[1]
    text = text.replace('预计释放等。相同 LotID', '预计释放等。在制针卡列支持 ProbeCard、Card、针卡。相同 LotID')
    text = text.replace('生产入口使用配方初解加单线程 CP-SAT 固定资源顺序调时的已验收设置。',
                        '生产入口保留原版配方初解。根据时间预算，程序还会尝试多种初始分配、遗传交叉和变异、'
                        '月末补排，并用单线程 CP-SAT 在固定资源顺序下优化时间。'
                        '程序先比较月内出片数，出片数相同时依次比较月内换线、全程换线、末批完工时间和资源占用结束时间。'
                        '小规模输入还会尝试完整模型。仅当摘要明确给出五项最优证明时，才可认定在该模型范围内最优。'
                        '排产摘要中的入选方案编号对应完整排程文件中的 hybridSearch.selected。\n')
    guide.write_text(text, encoding='utf-8-sig', newline='\r\n')


def build(base, output, seven_zip=None):
    if checksum(base) != BASE_SHA256:
        raise ValueError('Expected the original XMC CP Excel r2 Windows x64 package')
    output.mkdir(parents=True, exist_ok=True)
    target = output / ARCHIVE
    with TemporaryDirectory(dir=output) as work:
        staging = Path(work).resolve()
        with ZipFile(base) as archive:
            archive.extractall(staging)
        folder = (staging / BASE_FOLDER).rename(staging / FOLDER)
        for name in SOURCES:
            (folder / name).write_text((ROOT / name).read_text(encoding='utf-8'), encoding='utf-8', newline='\n')
        update_launchers(folder)
        manifest = folder / 'SHA256SUMS.txt'
        files = sorted(path for path in folder.rglob('*') if path.is_file() and path != manifest)
        rows = (f'{checksum(path)} *{path.relative_to(folder).as_posix()}\n' for path in files)
        manifest.write_text(''.join(rows), encoding='utf-8', newline='\r\n')

        # Keep ZIP member timestamps independent of checkout and extraction time.
        timestamp = datetime(2026, 12, 12, 12).timestamp()
        for path in [folder, *folder.rglob('*')]:
            os.utime(path, (timestamp, timestamp))
        package = staging / ARCHIVE
        if seven_zip:
            subprocess.run([seven_zip.resolve(), 'a', '-tzip', '-mm=Deflate', '-mx=9', '-mfb=258', '-mpass=6',
                            '-mmt=4', '-mtc=off', '-mcu=on', '-bso0', '-bsp0', '-bse1', ARCHIVE, FOLDER],
                           cwd=staging, check=True)
        else:
            with ZipFile(package, 'w', compression=ZIP_DEFLATED, compresslevel=9) as archive:
                for path in [*files, manifest]:
                    archive.write(path, path.relative_to(staging).as_posix())
        with ZipFile(package) as archive:
            expected = {path.relative_to(staging).as_posix() for path in [*files, manifest]}
            if expected != {info.filename for info in archive.infolist() if not info.is_dir()} or archive.testzip():
                raise ValueError('Output ZIP integrity check failed')
        package.replace(target)
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('base', type=Path, help='Original CP Excel r2 ZIP')
    parser.add_argument('output', type=Path, help='Output directory for the r3 ZIP')
    parser.add_argument('--seven-zip', type=Path, help='Optional 7z executable for smaller Deflate archives')
    args = parser.parse_args()
    package = build(args.base, args.output, args.seven_zip)
    print(f'{package.resolve()}\nSHA256 {checksum(package)}')


if __name__ == '__main__':
    main()
