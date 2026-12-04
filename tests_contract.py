"""Offline check of the contract extractor against every dev instruction."""
import json

import serve


def main():
  rows = [json.loads(line) for line in open("/home/acer/pledata/task_cards.jsonl")]
  for row in rows:
    instruction = row.get("instruction") or ""
    paths = serve.parse_deliverables(instruction)
    names = serve.parse_named_files(instruction, paths)
    contract = serve.parse_contract(instruction, paths, names)
    print(f"{row['task_id']:<38} n={len(contract):<4} {', '.join(contract[:14])}")


if __name__ == "__main__":
  main()
