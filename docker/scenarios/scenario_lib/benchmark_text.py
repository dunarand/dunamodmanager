"""Width-aware text presentation shared by the benchmark drivers."""

from __future__ import annotations

import shutil
import textwrap
from collections.abc import Mapping, Sequence
from itertools import zip_longest
from typing import Any


class TextReport:
    """Wrap prose and split wide tables into panels without dropping measurements."""

    def __init__(self) -> None:
        self.width = max(20, min(120, shutil.get_terminal_size(fallback=(80, 24)).columns))

    def text(self, value: str = "") -> None:
        for line in str(value).split("\n"):
            print(textwrap.fill(line, width=self.width) if line else "")

    def table(
        self, headers: Sequence[str], rows: Sequence[Sequence[str]], *, left: int = 1
    ) -> None:
        """Repeat the row label in each panel and align wrapped cells consistently."""
        if not rows:
            return
        widths = [
            min(
                max(len(header), *(len(str(row[i])) for row in rows)),
                min(32 if i == 0 else 18, self.width // 2) if i < left else self.width // 2,
            )
            for i, header in enumerate(headers)
        ]
        # Even very narrow terminals must leave space for a value and separator.
        widths[0] = min(widths[0], max(4, self.width // 3))
        panels: list[list[int]] = []
        panel = [0]
        for i in range(1, len(headers)):
            if sum(widths[j] for j in panel) + 3 * len(panel) + widths[i] > self.width:
                panels.append(panel)
                panel = [0]
            panel.append(i)
        panels.append(panel)

        for indices in panels:
            if indices != panels[0]:
                print()
            divider = "-+-".join("-" * widths[i] for i in indices)
            for row in [headers, *rows]:
                cells = [textwrap.wrap(str(row[i]), width=widths[i]) or [""] for i in indices]
                for lines in zip_longest(*cells, fillvalue=""):
                    print(
                        " | ".join(
                            f"{value:<{widths[i]}}" if i < left else f"{value:>{widths[i]}}"
                            for i, value in zip(indices, lines, strict=True)
                        )
                    )
                if row is headers:
                    print(divider)
            print(divider)

    def operations(
        self,
        headers: Sequence[str],
        operations: Mapping[str, dict[str, Any]],
        values: Sequence[Sequence[str]],
    ) -> None:
        """Keep volume qualifiers and unsuccessful phase reasons outside the grid."""
        rows = []
        notes = []
        for (name, data), measurements in zip(operations.items(), values, strict=True):
            count = data.get("count")
            counts = data.get("counts_per_trial", [])
            volume = (
                str(count)
                if count is not None
                else f"{counts} per trial"
                if counts
                else "unavailable"
            )
            unit, sep, detail = str(data.get("unit", "")).partition(" (")
            rows.append([name, f"{volume} {unit}".strip(), *measurements])
            details = ["(" + detail] if sep else []
            if data.get("status", "completed") != "completed":
                details.append(f"{data['status']}: {data.get('reason', '')}")
            if details:
                notes.append(f"  {name}: {'; '.join(details)}")
        self.table(headers, rows, left=2)
        if notes:
            self.text("\nOperation details:")
            for note in notes:
                self.text(note)
