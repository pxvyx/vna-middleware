import argparse
from collections import Counter, defaultdict
from pathlib import Path

from app.ingestion.extractor import extract_raw_data
from app.ingestion.reader import DicomReader, ReaderError
from app.ingestion.validator import normalize_and_validate


def scan_directory(root_dir: Path, max_samples: int = 5):
    reader = DicomReader()
    counts: Counter[str] = Counter()
    charset_counts: Counter[str] = Counter()
    modalities: Counter[str] = Counter()
    samples: dict[str, list[str]] = defaultdict(list)

    dcm_files = sorted(p for p in root_dir.rglob("*.dcm") if p.is_file())
    for file_path in dcm_files:
        try:
            ds = reader.read(file_path)
            raw = extract_raw_data(ds)
        except ReaderError as exc:
            key = f"REJECTED:{exc.reason_code}"
            counts[key] += 1
            if len(samples[key]) < max_samples:
                samples[key].append(f"{file_path.name}: {exc.detail}")
            continue

        cs_str = str(raw.specific_character_set) if raw.specific_character_set is not None else "<NONE>"
        charset_counts[cs_str] += 1
        mod_str = str(raw.modality) if raw.modality is not None else "<NONE>"
        modalities[mod_str] += 1

        outcome = normalize_and_validate(raw)
        if outcome.is_valid:
            counts["VALID"] += 1
        else:
            key = f"REJECTED:{outcome.reason_code}"
            counts[key] += 1
            if len(samples[key]) < max_samples:
                detail_str = "; ".join(i.detail for i in outcome.issues)
                samples[key].append(f"{file_path.name}: {detail_str}")

    return counts, charset_counts, modalities, samples


def main() -> None:
    parser = argparse.ArgumentParser(
        description="T9 Dry-run scanner: count VALID and REJECTED reason codes without DB writes."
    )
    parser.add_argument("directory", help="Root directory containing .dcm files")
    args = parser.parse_args()

    target = Path(args.directory)
    if not target.is_dir():
        raise SystemExit(f"Directory not found: {target}")

    counts, charset_counts, modalities, samples = scan_directory(target)
    total = sum(counts.values())

    print(f"\n=== Dry-run Scan Summary for {target} (Total: {total} files) ===")
    for key, count in sorted(counts.items()):
        print(f"  {key:<28}: {count}")

    print("\n--- Specific Character Set Distribution ---")
    for cs, count in charset_counts.most_common():
        print(f"  {cs:<28}: {count}")

    print("\n--- Modality Distribution ---")
    for mod, count in modalities.most_common():
        print(f"  {mod:<28}: {count}")

    if samples:
        print("\n--- Sample Rejected Details (up to 5 per reason) ---")
        for key, items in sorted(samples.items()):
            print(f"[{key}]")
            for item in items:
                print(f"  - {item}")


if __name__ == "__main__":
    main()