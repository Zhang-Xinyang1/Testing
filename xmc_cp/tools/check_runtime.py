"""Check the offline production package before importing a workbook."""
from hashlib import file_digest
from pathlib import Path

from ortools.sat.python import cp_model
from server_core import load_config, route_patterns
from production_cp import solve_production

root = Path(__file__).resolve().parents[1]
for row in (root / 'SHA256SUMS.txt').read_text(encoding='utf-8').splitlines():
    expected, name = row.split(' *', 1)
    with (root / name).open('rb') as source:
        if file_digest(source, 'sha256').hexdigest() != expected:
            raise SystemExit(f'文件校验未通过：{name}。请重新解压完整软件包。')
assert route_patterns() and load_config()['dataSource']['sheetMap'] and callable(solve_production)
model = cp_model.CpModel()
x = model.new_bool_var('verify')
model.add(x == 1)
if cp_model.CpSolver().solve(model) != cp_model.OPTIMAL:
    raise SystemExit('CP-SAT 环境校验未通过。')
print('校验通过：文件完整，Excel 读取器与 CP 求解器均已就绪。')
