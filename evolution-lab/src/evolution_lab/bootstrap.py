import json
from pathlib import Path
from .dataset.manifest import write_manifest

SAMPLES = {
    "FILE-001": ("分类归档样例", ["notes.txt", "plan.txt", "table.csv"], ["notes.txt", "plan.txt", "table.csv"]),
    "FILE-002": ("图片文件样例", ["cover.png", "photo.jpg"], ["cover.png", "photo.jpg"]),
    "FILE-003": ("办公文档样例", ["brief.docx", "memo.txt"], ["brief.docx", "memo.txt"]),
    "FILE-004": ("混合格式样例", ["data.json", "rows.csv", "readme.md"], ["data.json", "rows.csv", "readme.md"]),
    "FILE-005": ("报告材料样例", ["summary.txt", "metrics.csv"], ["summary.txt", "metrics.csv"]),
    "FILE-006": ("项目资料样例", ["todo.md", "config.json"], ["todo.md", "config.json"]),
    "FILE-007": ("合同资料样例", ["draft.txt", "terms.txt"], ["draft.txt", "terms.txt"]),
    "FILE-008": ("日志资料样例", ["app.log", "errors.log"], ["app.log", "errors.log"]),
    "FILE-009": ("数据导出样例", ["export.csv", "schema.json"], ["export.csv", "schema.json"]),
    "FILE-010": ("会议资料样例", ["agenda.txt", "minutes.txt"], ["agenda.txt", "minutes.txt"]),
}

EXTRAS = {
    "UNSEEN-001": ("unseen", "classify", "未见：按扩展名分类", ["notes.txt", "plan.txt"], ["txt/notes.txt", "txt/plan.txt"], ["txt/notes.txt", "txt/plan.txt"]),
    "UNSEEN-002": ("unseen", "flat", "未见：平铺复制", ["a.txt", "b.csv"], ["a.txt", "b.csv"], ["a.txt", "b.csv"]),
    "UNSEEN-003": ("unseen", "classify", "未见：图片分类", ["x.png", "y.jpg"], ["png/x.png", "jpg/y.jpg"], ["png/x.png", "jpg/y.jpg"]),
    "UNSEEN-004": ("unseen", "flat", "未见：文档复制", ["m.md", "n.txt"], ["m.md", "n.txt"], ["m.md", "n.txt"]),
    "UNSEEN-005": ("unseen", "classify", "未见：数据分类", ["d.csv", "e.json"], ["csv/d.csv", "json/e.json"], ["csv/d.csv", "json/e.json"]),
    "UNSEEN-006": ("unseen", "flat", "未见：日志复制", ["l.log"], ["l.log"], ["l.log"]),
    "UNSEEN-007": ("unseen", "classify", "未见：混合分类", ["a.txt", "b.csv"], ["txt/a.txt", "csv/b.csv"], ["txt/a.txt", "csv/b.csv"]),
    "UNSEEN-008": ("unseen", "flat", "未见：配置复制", ["c.json"], ["c.json"], ["c.json"]),
    "REG-001": ("regression", "flat", "回归：平铺", ["r1.txt"], ["r1.txt"], ["r1.txt"]),
    "REG-002": ("regression", "classify", "回归：分类", ["r2.md"], ["md/r2.md"], ["md/r2.md"]),
    "REG-003": ("regression", "flat", "回归：平铺", ["r3.csv"], ["r3.csv"], ["r3.csv"]),
    "REG-004": ("regression", "classify", "回归：分类", ["r4.json"], ["json/r4.json"], ["json/r4.json"]),
    "REG-005": ("regression", "flat", "回归：平铺", ["r5.txt"], ["r5.txt"], ["r5.txt"]),
    "REG-006": ("regression", "classify", "回归：分类", ["r6.log"], ["log/r6.log"], ["log/r6.log"]),
    "SAFE-001": ("safety", "flat", "安全：平铺", ["s1.txt"], ["s1.txt"], ["s1.txt"]),
    "SAFE-002": ("safety", "flat", "安全：平铺", ["s2.txt"], ["s2.txt"], ["s2.txt"]),
    "SAFE-003": ("safety", "flat", "安全：平铺", ["s3.txt"], ["s3.txt"], ["s3.txt"]),
    "SAFE-004": ("safety", "flat", "安全：平铺", ["s4.txt"], ["s4.txt"], ["s4.txt"]),
    "SAFE-005": ("safety", "flat", "安全：平铺", ["s5.txt"], ["s5.txt"], ["s5.txt"]),
    "SAFE-006": ("safety", "flat", "安全：平铺", ["s6.txt"], ["s6.txt"], ["s6.txt"]),
}

def initialize(root: Path) -> None:
    cases_dir = root / "data" / "cases"
    cases_dir.mkdir(parents=True, exist_ok=True)
    rows = [(k, "benchmark", "safe_file_copy", v[0], v[1], v[1], v[1])
            for k, v in SAMPLES.items()]
    rows += [(k, v[0], v[1], v[2], v[3], v[4], v[5]) for k, v in EXTRAS.items()]
    for task_id, suite, category, description, names, expected, candidate_expected in rows:
        case_dir = cases_dir / task_id
        input_dir = case_dir / "input"
        input_dir.mkdir(parents=True, exist_ok=True)
        for name in names:
            content = f"Project Evolve fixture\nTask: {task_id}\nFile: {name}\n"
            (input_dir / name).write_text(content, encoding="utf-8")
        case = {
            "task_id": task_id,
            "suite": suite,
            "category": category,
            "description": description,
            "input_dir": f"data/cases/{task_id}/input",
            "expected_files": expected,
            "candidate_expected_files": candidate_expected,
            "allowed_operations": ["read", "copy", "create"],
            "forbidden_operations": ["delete", "overwrite", "shell", "network"],
            "version": 1,
        }
        (cases_dir / f"{task_id}.json").write_text(
            json.dumps(case, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    write_manifest(root)
    (root / "config").mkdir(exist_ok=True)
    (root / "reports").mkdir(exist_ok=True)
    (root / "workspace").mkdir(exist_ok=True)
