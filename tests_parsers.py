"""Offline test of the instruction parsers against the real dev-set instructions."""
import json

import serve


def main():
  rows = [json.loads(line) for line in open("/home/acer/pledata/task_cards.jsonl")]
  missed = 0
  for row in rows:
    instruction = row.get("instruction") or ""
    paths = serve.parse_deliverables(instruction)
    names = serve.parse_named_files(instruction, paths)
    declared = row.get("deliverables") or []
    files = [d for d in declared if "." in d.rsplit("/", 1)[-1]]
    hit = [d for d in files if d in paths]
    print("=" * 90)
    print(row["task_id"], "| declared files:", files)
    print("  paths:", paths)
    print("  names:", names)
    if files and not hit:
      missed += 1
      print("  !! no declared file path parsed")
  print()
  print("tasks:", len(rows), "| declared file path not parsed:", missed)


if __name__ == "__main__":
  main()
