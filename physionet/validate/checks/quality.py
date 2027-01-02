"""Data quality validation checks."""

from collections import Counter
from pathlib import Path
from typing import Optional, Callable

from physionet.validate.models import CheckResult, ValidationIssue, CheckCategory, Severity
from physionet.validate.config import ValidationConfig, is_ignored_path
from physionet.validate.checks.csv_formats import find_files_by_suffix, get_csv_layout


def check_quality(path: Path, config: ValidationConfig, progress_callback: Optional[Callable[[str], None]] = None) -> CheckResult:
    """
    Check data quality.

    Validates:
    - Missing value thresholds
    - Value range plausibility
    - Data type consistency

    Args:
        path: Path to dataset directory
        config: Validation configuration
        progress_callback: Optional callback to report progress

    Returns:
        CheckResult with any quality issues found
    """
    result = CheckResult(category=CheckCategory.QUALITY)

    # Find and validate CSV files
    csv_files = find_files_by_suffix(path, ".csv")
    for i, csv_file in enumerate(csv_files):
        if progress_callback:
            progress_callback(f"Checking {csv_file.name} ({i+1}/{len(csv_files)} CSV files)")

        if is_ignored_path(csv_file, path, config.ignore_patterns):
            continue

        _check_csv_quality(csv_file, path, config, result)

    return result


def _check_csv_quality(csv_file: Path, base_path: Path, config: ValidationConfig, result: CheckResult) -> None:
    """Check quality metrics for a CSV file."""
    try:
        layout = get_csv_layout(csv_file)
        with open(csv_file, "r", encoding="utf-8") as f:
            columns, reader = layout.columns_and_rows(f)
            name_counts = Counter(columns)
            column_stats = [{"total": 0, "missing": 0, "values": []} for _ in columns]

            # Determine if we should sample this file
            rows_scanned = 0
            partial_scan = False
            # Says which rows were checked when not all of them were
            scan_scope = ""
            max_rows = config.max_rows_to_scan

            # Sample if enabled and file is large
            if config.sample_large_files and max_rows:
                all_rows = list(reader)
                total_rows = len(all_rows)

                if total_rows > max_rows:
                    partial_scan = True
                    scan_scope = f", in a sample of the file's {total_rows} rows"
                    # Sample evenly distributed rows
                    step = total_rows / max_rows
                    sampled_indices = [int(i * step) for i in range(max_rows)]
                    rows_to_scan = [all_rows[i] for i in sampled_indices]
                else:
                    rows_to_scan = all_rows
            else:
                rows_to_scan = reader

            for row in rows_to_scan:
                # Stop if we've hit the limit (when not sampling)
                if max_rows and not config.sample_large_files and rows_scanned >= max_rows:
                    partial_scan = True
                    scan_scope = ", at the start of the file"
                    break
                rows_scanned += 1

                # Missing trailing fields count as empty. Integrity reports surplus fields.
                for index, col in enumerate(columns):
                    value = row[index] if index < len(row) else None
                    stats = column_stats[index]
                    stats["total"] += 1

                    # Check for missing values
                    if not value or value.strip() in ("", "NA", "N/A", "NULL", "null", "None", "NaN"):
                        stats["missing"] += 1
                    else:
                        # Store value for range checking if configured
                        if col.lower().replace("_", " ") in [k.lower().replace("_", " ") for k in config.value_ranges]:
                            try:
                                numeric_value = float(value.strip())
                                stats["values"].append(numeric_value)
                            except ValueError:
                                pass

            # Analyze results
            for index, (col, stats) in enumerate(zip(columns, column_stats), start=1):
                if stats["total"] == 0:
                    continue

                label = f"'{col}'"
                if name_counts[col] > 1:
                    label += f" (column {index})"

                # Check missing value threshold
                missing_ratio = stats["missing"] / stats["total"]
                if stats["missing"] and missing_ratio >= config.missing_value_threshold:
                    if not partial_scan and stats["missing"] == stats["total"]:
                        message = f"Column {label} is completely empty (100% missing values)"
                        suggestion = f"Consider removing empty column {label} or adding data"
                    else:
                        message = (
                            f"Column {label} has missing values in {stats['missing']} of "
                            f"{stats['total']} rows checked ({missing_ratio:.1%}){scan_scope}"
                        )
                        suggestion = f"Review missing values in column {label}"
                    result.issues.append(
                        ValidationIssue(
                            severity=Severity.WARNING,
                            category=CheckCategory.QUALITY,
                            file=str(csv_file.relative_to(base_path)),
                            column=col,
                            message=message,
                            suggestion=suggestion,
                        )
                    )

                # Check value ranges
                for range_key, (min_val, max_val) in config.value_ranges.items():
                    if col.lower().replace("_", " ") == range_key.lower().replace("_", " "):
                        for value in stats["values"]:
                            if value < min_val or value > max_val:
                                result.issues.append(
                                    ValidationIssue(
                                        severity=Severity.WARNING,
                                        category=CheckCategory.QUALITY,
                                        file=str(csv_file.relative_to(base_path)),
                                        column=col,
                                        value=str(value),
                                        message=f"Value {value} in {label} outside expected range [{min_val}, {max_val}]",
                                        suggestion="Verify data accuracy or adjust validation ranges",
                                    )
                                )
                                # Limit warnings per column
                                break

    except Exception as e:
        result.issues.append(
            ValidationIssue(
                severity=Severity.WARNING,
                category=CheckCategory.QUALITY,
                file=str(csv_file.relative_to(base_path)),
                message=f"Could not perform quality checks: {str(e)}",
            )
        )
