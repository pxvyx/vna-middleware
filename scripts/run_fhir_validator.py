"""Run the official HL7 FHIR Validator (validator_cli.jar) using portable Java (>= 17).

Validates:
1. Positive set: ``fhir_profiles/StructureDefinition-vna-object-key.json`` + all JSON files
   under ``reports/fhir_samples/`` (excluding ``negative_cases/``).
2. Negative set: all JSON files under ``reports/fhir_samples/negative_cases/``.

Produces:
- ``reports/fhir_validation_report.json`` (positive raw validator output)
- ``reports/fhir_validation_negative_report.json`` (negative raw validator output)
- ``reports/fhir_validation_summary.json`` (aggregated summary)

Exits with code 0 iff positive total_errors == 0 AND negative files_caught_with_errors == 3.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = PROJECT_ROOT / "tools"
PROFILES_DIR = PROJECT_ROOT / "fhir_profiles"
SAMPLES_DIR = PROJECT_ROOT / "reports" / "fhir_samples"
NEGATIVE_DIR = SAMPLES_DIR / "negative_cases"

POSITIVE_REPORT = PROJECT_ROOT / "reports" / "fhir_validation_report.json"
NEGATIVE_REPORT = PROJECT_ROOT / "reports" / "fhir_validation_negative_report.json"
SUMMARY_REPORT = PROJECT_ROOT / "reports" / "fhir_validation_summary.json"

FHIR_VERSION = "4.0.1"
FILE_EXT_URL = "http://hl7.org/fhir/StructureDefinition/operationoutcome-file"
# Upstream mismatch in HL7 validator_cli >= 7.0.10: hl7.terminology#7.5.0 ships
# DICOM CID 29 (2025.3.20250714) containing 10 new codes not yet in tx.fhir.org's
# DCM|01 CodeSystem, causing TerminologyEngine to emit VALUESET_INVALID_FOR_VALIDATION
# whenever an extensible code outside CID 29 (such as RTSTRUCT) is checked.
# Suppressing only VALUESET_INVALID_FOR_VALIDATION preserves full live tx.fhir.org
# code validation and extensible-binding warnings.
ADVISOR_SUPPRESSIONS = ["VALUESET_INVALID_FOR_VALIDATION"]


def _parse_java_major(version_text: str) -> int | None:
    match = re.search(r'version\s+"(\d+)(?:\.(\d+))?', version_text)
    if not match:
        return None
    major = int(match.group(1))
    if major == 1 and match.group(2):
        return int(match.group(2))
    return major


def find_portable_java(min_major: int = 17) -> tuple[Path, str]:
    """Locate a portable java.exe (>= min_major) inside tools/."""
    candidates: list[Path] = []
    preferred = TOOLS_DIR / "jdk21" / "bin" / "java.exe"
    if preferred.is_file():
        candidates.append(preferred)

    if TOOLS_DIR.is_dir():
        for path in sorted(TOOLS_DIR.rglob("java.exe")):
            if path.parent.name.lower() == "bin" and path not in candidates:
                candidates.append(path)

    for java_exe in candidates:
        proc = subprocess.run(
            [str(java_exe), "-version"],
            capture_output=True,
            text=True,
            check=False,
        )
        combined = (proc.stderr or "") + "\n" + (proc.stdout or "")
        major = _parse_java_major(combined)
        if major is not None and major >= min_major:
            first_line = next(
                (line.strip() for line in combined.splitlines() if line.strip()),
                f"Java {major}",
            )
            return java_exe, first_line

    raise FileNotFoundError(
        f"No portable Java >= {min_major} found under '{TOOLS_DIR}' "
        "(expected tools/jdk21/bin/java.exe or tools/**/bin/java.exe)."
    )


def find_validator_jar() -> Path:
    jar_path = TOOLS_DIR / "validator_cli.jar"
    if not jar_path.is_file() or jar_path.stat().st_size == 0:
        raise FileNotFoundError(
            f"HL7 FHIR Validator JAR not found or empty at '{jar_path}'."
        )
    return jar_path


def _collect_positive_files() -> list[Path]:
    files: list[Path] = []
    sd_file = PROFILES_DIR / "StructureDefinition-vna-object-key.json"
    if sd_file.is_file():
        files.append(sd_file)
    for path in sorted(SAMPLES_DIR.rglob("*.json")):
        if NEGATIVE_DIR in path.parents:
            continue
        files.append(path)
    return files


def _collect_negative_files() -> list[Path]:
    if not NEGATIVE_DIR.is_dir():
        return []
    return sorted(NEGATIVE_DIR.glob("*.json"))


def _run_validator(
    java_exe: Path,
    jar_path: Path,
    target_files: list[Path],
    output_path: Path,
    advisor_path: Path,
) -> tuple[int, str]:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.exists():
        output_path.unlink()

    cmd = [
        str(java_exe),
        "-Xmx4g",
        "-jar",
        str(jar_path),
        "-version",
        FHIR_VERSION,
        "-ig",
        str(PROFILES_DIR),
        "-advisor-file",
        str(advisor_path),
        "-output",
        str(output_path),
        *[str(f) for f in target_files],
    ]
    print(
        f"\nRunning HL7 FHIR Validator on {len(target_files)} file(s) "
        f"-> {output_path.relative_to(PROJECT_ROOT)}",
        flush=True,
    )
    proc = subprocess.Popen(
        cmd,
        cwd=str(PROJECT_ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    captured_lines: list[str] = []
    assert proc.stdout is not None
    for line in proc.stdout:
        captured_lines.append(line)
        print(f"  [validator] {line}", end="", flush=True)
    proc.wait()
    combined_output = "".join(captured_lines)
    if not output_path.is_file():
        raise RuntimeError(
            f"Validator did not produce '{output_path}' (exit={proc.returncode}).\n"
            f"Output tail:\n{combined_output[-2000:]}"
        )
    return proc.returncode, combined_output


def _extract_banner_metadata(log_text: str) -> tuple[str, str]:
    validator_version = "unknown"
    terminology_server = "http://tx.fhir.org"

    ver_match = re.search(
        r"FHIR Validation tool Version\s+([^\r\n]+)",
        log_text,
    )
    if ver_match:
        validator_version = ver_match.group(1).strip()

    tx_match = re.search(
        r"Terminology server\s+(https?://\S+)",
        log_text,
        re.IGNORECASE,
    )
    if tx_match:
        terminology_server = tx_match.group(1).strip().rstrip(".,;")

    return validator_version, terminology_server


def _normalize_file_label(raw_file: str | None, fallback_index: int) -> str:
    if not raw_file:
        return f"unknown_file_{fallback_index}"
    try:
        rel = Path(raw_file).resolve().relative_to(PROJECT_ROOT.resolve())
        return rel.as_posix()
    except ValueError:
        return raw_file.replace("\\", "/")


def _extract_outcomes(report_data: dict[str, Any]) -> list[tuple[str, list[dict[str, Any]]]]:
    """Extract (file_label, issues) pairs from Validator Bundle or OperationOutcome."""
    outcomes: list[tuple[str, list[dict[str, Any]]]] = []
    res_type = report_data.get("resourceType")

    if res_type == "Bundle":
        for idx, entry in enumerate(report_data.get("entry", []), start=1):
            resource = entry.get("resource", {})
            if resource.get("resourceType") != "OperationOutcome":
                continue
            file_label = None
            for ext in resource.get("extension", []):
                if ext.get("url") == FILE_EXT_URL:
                    file_label = ext.get("valueString")
                    break
            outcomes.append(
                (_normalize_file_label(file_label, idx), resource.get("issue", []))
            )
    elif res_type == "OperationOutcome":
        file_label = None
        for ext in report_data.get("extension", []):
            if ext.get("url") == FILE_EXT_URL:
                file_label = ext.get("valueString")
                break
        outcomes.append(
            (_normalize_file_label(file_label, 1), report_data.get("issue", []))
        )
    else:
        raise ValueError(f"Unexpected validator report resourceType: {res_type!r}")

    return outcomes


def _issue_message(issue: dict[str, Any]) -> str:
    details = issue.get("details") or {}
    text = details.get("text") or issue.get("diagnostics") or "(no message)"
    exprs = issue.get("expression") or []
    loc = f" @ {exprs[0]}" if exprs else ""
    return f"{text}{loc}"


def _classify_warning(message: str) -> str:
    if "dom-6" in message or "should have narrative" in message.lower():
        return "dom-6: Resource should have narrative for robust management"
    if "cid29" in message.lower() or "acquisitionmodality" in message.lower() or "RTSTRUCT" in message:
        return "Modality ValueSet (CID 29 / RTSTRUCT extensible binding)"
    if "urn:vna:issuer:" in message or "urn:oid:" in message:
        return "Custom/OID identifier system URI notice"
    if "http://dicom.nema.org/resources/ontology/DCM" in message:
        return "DICOM DCM CodeSystem warning"
    if "Constraint failed:" in message:
        return message.split("@")[0].strip()
    return message.split("@")[0].strip()[:120]


def _summarize_positive(report_path: Path) -> dict[str, Any]:
    data = json.loads(report_path.read_text(encoding="utf-8"))
    outcomes = _extract_outcomes(data)

    total_errors = 0
    total_warnings = 0
    total_information = 0
    files_passed = 0
    warning_counter: Counter[str] = Counter()
    per_file_results: list[dict[str, Any]] = []

    for file_label, issues in outcomes:
        errors: list[str] = []
        warnings: list[str] = []
        infos = 0

        for issue in issues:
            severity = issue.get("severity", "").lower()
            msg = _issue_message(issue)
            if severity in ("error", "fatal"):
                errors.append(msg)
            elif severity == "warning":
                warnings.append(msg)
                warning_counter[_classify_warning(msg)] += 1
            elif severity == "information":
                infos += 1

        passed = len(errors) == 0
        if passed:
            files_passed += 1
        total_errors += len(errors)
        total_warnings += len(warnings)
        total_information += infos

        per_file_results.append(
            {
                "file": file_label,
                "passed": passed,
                "errors": len(errors),
                "warnings": len(warnings),
                "information": infos,
                "error_messages": errors,
                "warning_messages": warnings,
            }
        )

    return {
        "total_files": len(outcomes),
        "files_passed": files_passed,
        "total_errors": total_errors,
        "total_warnings": total_warnings,
        "total_information": total_information,
        "warning_breakdown": dict(warning_counter.most_common()),
        "per_file_results": per_file_results,
    }


def _summarize_negative(report_path: Path) -> dict[str, Any]:
    data = json.loads(report_path.read_text(encoding="utf-8"))
    outcomes = _extract_outcomes(data)

    files_caught = 0
    per_file_errors: list[dict[str, Any]] = []

    for file_label, issues in outcomes:
        errors = [
            _issue_message(issue)
            for issue in issues
            if issue.get("severity", "").lower() in ("error", "fatal")
        ]
        if errors:
            files_caught += 1
        per_file_errors.append(
            {
                "file": file_label,
                "caught": len(errors) > 0,
                "error_count": len(errors),
                "errors": errors,
            }
        )

    return {
        "total_files": len(outcomes),
        "files_caught_with_errors": files_caught,
        "per_file_errors": per_file_errors,
    }


def main() -> int:
    java_exe, java_version = find_portable_java(min_major=17)
    jar_path = find_validator_jar()

    positive_files = _collect_positive_files()
    negative_files = _collect_negative_files()

    if not positive_files:
        print("ERROR: No positive JSON files found to validate.", file=sys.stderr)
        return 1
    if len(negative_files) != 3:
        print(
            f"ERROR: Expected 3 negative JSON files in '{NEGATIVE_DIR}', found {len(negative_files)}.",
            file=sys.stderr,
        )
        return 1

    print(f"Using Java      : {java_exe} ({java_version})", flush=True)
    print(f"Using Validator : {jar_path} ({jar_path.stat().st_size / (1024 * 1024):.1f} MB)", flush=True)

    with tempfile.TemporaryDirectory(prefix="fhir_advisor_") as tmp_dir:
        advisor_path = Path(tmp_dir) / "advisor.json"
        advisor_path.write_text(
            json.dumps({"suppress": ADVISOR_SUPPRESSIONS}, indent=2) + "\n",
            encoding="utf-8",
        )
        _, pos_log = _run_validator(
            java_exe, jar_path, positive_files, POSITIVE_REPORT, advisor_path
        )
        _, _ = _run_validator(
            java_exe, jar_path, negative_files, NEGATIVE_REPORT, advisor_path
        )

    validator_version, tx_server = _extract_banner_metadata(pos_log)
    positive_summary = _summarize_positive(POSITIVE_REPORT)
    negative_summary = _summarize_negative(NEGATIVE_REPORT)

    summary = {
        "validator_version": validator_version,
        "java_version": java_version,
        "fhir_version": FHIR_VERSION,
        "terminology_server": tx_server,
        "positive_summary": positive_summary,
        "negative_summary": negative_summary,
    }

    SUMMARY_REPORT.parent.mkdir(parents=True, exist_ok=True)
    SUMMARY_REPORT.write_text(
        json.dumps(summary, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    # Print concise summary table
    print("\n================ HL7 FHIR R4 VALIDATION SUMMARY ================")
    print(f"Validator Version  : {validator_version}")
    print(f"FHIR Version       : {FHIR_VERSION}")
    print(f"Terminology Server : {tx_server}")
    print("----------------------------------------------------------------")
    print(
        f"Positive Set       : {positive_summary['files_passed']}/{positive_summary['total_files']} passed | "
        f"Errors={positive_summary['total_errors']} | "
        f"Warnings={positive_summary['total_warnings']} | "
        f"Info={positive_summary['total_information']}"
    )
    if positive_summary["total_errors"] > 0:
        print("  Positive Errors:")
        for item in positive_summary["per_file_results"]:
            if item["errors"] > 0:
                print(f"    - {item['file']} ({item['errors']} error(s)):")
                for err in item["error_messages"]:
                    print(f"        * {err}")

    if positive_summary["warning_breakdown"]:
        print("  Warning Breakdown:")
        for category, count in positive_summary["warning_breakdown"].items():
            print(f"    - [{count:>4d}] {category}")

    print("----------------------------------------------------------------")
    print(
        f"Negative Set       : {negative_summary['files_caught_with_errors']}/{negative_summary['total_files']} "
        "caught with errors (expected 3/3)"
    )
    for item in negative_summary["per_file_errors"]:
        status = "CAUGHT" if item["caught"] else "MISSED"
        first_err = item["errors"][0] if item["errors"] else "(none)"
        print(f"  - [{status}] {item['file']} ({item['error_count']} error(s)): {first_err}")
    print("================================================================")
    print(f"Summary written to : {SUMMARY_REPORT.relative_to(PROJECT_ROOT)}")

    ok = (
        positive_summary["total_files"] > 0
        and positive_summary["total_errors"] == 0
        and negative_summary["files_caught_with_errors"] == 3
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
