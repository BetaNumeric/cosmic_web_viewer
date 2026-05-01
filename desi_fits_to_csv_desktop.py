import csv
import gzip
import math
import queue
import threading
import tkinter as tk
from dataclasses import dataclass
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Iterable

try:
    from astropy.io import fits
except Exception as exc:  # pragma: no cover
    raise SystemExit(
        "This app requires astropy. Install it with: pip install astropy"
    ) from exc


LIGHT_SPEED_KM_S = 299792.458
H0_KM_S_MPC = 70.0
OMEGA_M = 0.3
OMEGA_L = 0.7

COLUMN_ALIASES = {
    "RA": ("RA", "TARGET_RA", "RADEG", "RA_DEG", "PLUG_RA", "ALPHA_J2000"),
    "DEC": ("DEC", "TARGET_DEC", "DEDEG", "DEC_DEG", "PLUG_DEC", "DELTA_J2000"),
    "Z": ("Z", "REDSHIFT", "Z_NOT4CLUS", "ZBEST", "Z_RR", "Z_QN"),
}
DERIVED_Z_REQUESTS = {"Z", "REDSHIFT"}


@dataclass(frozen=True)
class ExportJob:
    file_paths: tuple[Path, ...]
    hdu_index: int
    hdu_name: str
    common_columns: tuple[str, ...]
    selected_columns: tuple[str, ...]
    row_limit: int
    sample_step: int
    chunk_size: int
    output_path: Path
    compress_output: bool
    include_header: bool
    combine_files: bool
    skip_missing_columns: bool
    add_derived_z: bool
    derived_z_source: str
    export_point_cloud: bool


@dataclass(frozen=True)
class ColumnSpec:
    output_name: str
    source_name: str | None
    derive_from_velocity: bool = False


@dataclass(frozen=True)
class FileExportResult:
    written_total: int
    rows_written: int
    header_written: bool


def comoving_distance_mpc(z: float, steps: int = 128) -> float:
    if not math.isfinite(z) or z <= 0:
        return 0.0
    dz = z / steps
    integral = 0.0
    for idx in range(steps):
        z_mid = (idx + 0.5) * dz
        ez = math.sqrt(OMEGA_M * (1 + z_mid) ** 3 + OMEGA_L)
        integral += dz / ez
    return (LIGHT_SPEED_KM_S / H0_KM_S_MPC) * integral


def spherical_to_cartesian(ra_deg: float, dec_deg: float, radius: float) -> tuple[float, float, float]:
    ra = math.radians(ra_deg)
    dec = math.radians(dec_deg)
    x = radius * math.cos(dec) * math.cos(ra)
    y = radius * math.sin(dec)
    z = radius * math.cos(dec) * math.sin(ra)
    return x, y, z


class BatchFitsToCsvApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("DESI FITS Batch to CSV Exporter")
        self.root.geometry("1180x820")

        self.file_paths: list[Path] = []
        self.worker_thread: threading.Thread | None = None
        self.stop_requested = threading.Event()
        self.progress_queue: queue.Queue[tuple[str, object]] = queue.Queue()

        self.selected_hdu = tk.StringVar(value="")
        self.output_path = tk.StringVar(value="")
        self.row_limit = tk.StringVar(value="0")
        self.sample_step = tk.StringVar(value="1")
        self.chunk_size = tk.StringVar(value="50000")
        self.columns_text = tk.StringVar(value="")
        self.include_header = tk.BooleanVar(value=True)
        self.compress_output = tk.BooleanVar(value=False)
        self.combine_files = tk.BooleanVar(value=True)
        self.skip_missing_columns = tk.BooleanVar(value=False)
        self.add_derived_z = tk.BooleanVar(value=True)
        self.export_point_cloud = tk.BooleanVar(value=False)
        self.derived_z_source = tk.StringVar(value="Auto")
        self.status_text = tk.StringVar(value="Choose one or more FITS files to begin.")
        self.progress_text = tk.StringVar(value="Idle")

        self.file_hdu_info: dict[Path, list[dict]] = {}
        self.common_hdus: list[dict] = []

        self._build_ui()
        self.root.after(100, self._poll_queue)

    def _build_ui(self) -> None:
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(0, weight=1)

        outer = ttk.Frame(self.root, padding=12)
        outer.grid(sticky="nsew")
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(2, weight=1)

        top = ttk.LabelFrame(outer, text="1) FITS files", padding=10)
        top.grid(row=0, column=0, sticky="ew")
        top.columnconfigure(0, weight=1)
        top.columnconfigure(1, weight=1)
        top.columnconfigure(2, weight=1)

        btns = ttk.Frame(top)
        btns.grid(row=0, column=0, columnspan=3, sticky="w")
        ttk.Button(btns, text="Choose FITS files…", command=self.choose_files).grid(row=0, column=0, padx=(0, 8))
        ttk.Button(btns, text="Choose folder…", command=self.choose_folder).grid(row=0, column=1, padx=(0, 8))
        ttk.Button(btns, text="Clear file list", command=self.clear_files).grid(row=0, column=2)

        self.file_count_label = ttk.Label(top, text="No files selected")
        self.file_count_label.grid(row=1, column=0, columnspan=3, sticky="w", pady=(10, 4))

        file_list_frame = ttk.Frame(top)
        file_list_frame.grid(row=2, column=0, columnspan=3, sticky="nsew")
        top.rowconfigure(2, weight=1)
        file_list_frame.columnconfigure(0, weight=1)
        file_list_frame.rowconfigure(0, weight=1)

        self.file_listbox = tk.Listbox(file_list_frame, height=8, selectmode=tk.EXTENDED)
        self.file_listbox.grid(row=0, column=0, sticky="nsew")
        file_scroll = ttk.Scrollbar(file_list_frame, orient="vertical", command=self.file_listbox.yview)
        file_scroll.grid(row=0, column=1, sticky="ns")
        self.file_listbox.configure(yscrollcommand=file_scroll.set)

        middle = ttk.LabelFrame(outer, text="2) Export settings", padding=10)
        middle.grid(row=1, column=0, sticky="ew", pady=(12, 0))
        for col in range(4):
            middle.columnconfigure(col, weight=1)

        ttk.Label(middle, text="Common table HDU").grid(row=0, column=0, sticky="w")
        self.hdu_combo = ttk.Combobox(middle, textvariable=self.selected_hdu, state="readonly")
        self.hdu_combo.grid(row=1, column=0, sticky="ew", padx=(0, 8))
        self.hdu_combo.bind("<<ComboboxSelected>>", lambda _e: self.on_hdu_selected())

        ttk.Label(middle, text="Global row limit (0 = no limit)").grid(row=0, column=1, sticky="w")
        ttk.Entry(middle, textvariable=self.row_limit).grid(row=1, column=1, sticky="ew", padx=(0, 8))

        ttk.Label(middle, text="Sample every Nth row").grid(row=0, column=2, sticky="w")
        ttk.Entry(middle, textvariable=self.sample_step).grid(row=1, column=2, sticky="ew", padx=(0, 8))

        ttk.Label(middle, text="Chunk size").grid(row=0, column=3, sticky="w")
        ttk.Entry(middle, textvariable=self.chunk_size).grid(row=1, column=3, sticky="ew")

        ttk.Label(middle, text="Columns to export (blank = all common columns)").grid(
            row=2, column=0, columnspan=4, sticky="w", pady=(10, 0)
        )
        ttk.Entry(middle, textvariable=self.columns_text).grid(row=3, column=0, columnspan=4, sticky="ew")

        opts = ttk.Frame(middle)
        opts.grid(row=4, column=0, columnspan=4, sticky="ew", pady=(10, 0))
        opts.columnconfigure(10, weight=1)
        ttk.Button(opts, text="Viewer preset", command=self.apply_viewer_preset).grid(row=0, column=0, padx=(0, 8))
        ttk.Button(opts, text="All common columns", command=lambda: self.columns_text.set("")).grid(row=0, column=1, padx=(0, 8))
        ttk.Checkbutton(opts, text="Include CSV header", variable=self.include_header).grid(row=0, column=2, padx=(0, 8))
        ttk.Checkbutton(opts, text="Compress as .csv.gz", variable=self.compress_output).grid(row=0, column=3, padx=(0, 8))
        ttk.Checkbutton(opts, text="Combine files into one CSV", variable=self.combine_files).grid(row=0, column=4, padx=(0, 8))
        ttk.Checkbutton(opts, text="Skip files missing columns", variable=self.skip_missing_columns).grid(row=0, column=5, padx=(0, 8))
        ttk.Checkbutton(opts, text="Add derived Z column", variable=self.add_derived_z).grid(row=0, column=6, padx=(0, 8))
        ttk.Label(opts, text="Z source").grid(row=0, column=7, padx=(8, 4))
        ttk.Combobox(
            opts,
            textvariable=self.derived_z_source,
            state="readonly",
            width=12,
            values=("Auto", "Vcmb", "HV"),
        ).grid(row=0, column=8, padx=(0, 8))
        ttk.Button(opts, text="Choose output…", command=self.choose_output).grid(row=0, column=9, padx=(0, 8))
        ttk.Label(opts, textvariable=self.output_path).grid(row=0, column=10, sticky="ew")
        ttk.Checkbutton(
            opts,
            text="Export point cloud X/Y/Z",
            variable=self.export_point_cloud,
        ).grid(row=1, column=0, columnspan=3, sticky="w", pady=(8, 0))

        lower = ttk.Panedwindow(outer, orient=tk.VERTICAL)
        lower.grid(row=2, column=0, sticky="nsew", pady=(12, 0))

        info_frame = ttk.LabelFrame(lower, text="3) Common HDUs / columns", padding=10)
        preview_frame = ttk.LabelFrame(lower, text="4) Log", padding=10)
        lower.add(info_frame, weight=1)
        lower.add(preview_frame, weight=2)

        info_frame.columnconfigure(0, weight=1)
        info_frame.rowconfigure(0, weight=1)
        self.info_text = tk.Text(info_frame, height=14, wrap="word")
        self.info_text.grid(row=0, column=0, sticky="nsew")
        info_scroll = ttk.Scrollbar(info_frame, orient="vertical", command=self.info_text.yview)
        info_scroll.grid(row=0, column=1, sticky="ns")
        self.info_text.configure(yscrollcommand=info_scroll.set)

        preview_frame.columnconfigure(0, weight=1)
        preview_frame.rowconfigure(0, weight=1)
        self.log_text = tk.Text(preview_frame, height=20, wrap="word")
        self.log_text.grid(row=0, column=0, sticky="nsew")
        log_scroll = ttk.Scrollbar(preview_frame, orient="vertical", command=self.log_text.yview)
        log_scroll.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=log_scroll.set)

        bottom = ttk.Frame(outer)
        bottom.grid(row=3, column=0, sticky="ew", pady=(12, 0))
        bottom.columnconfigure(1, weight=1)

        self.start_button = ttk.Button(bottom, text="Start export", command=self.start_export)
        self.start_button.grid(row=0, column=0, padx=(0, 8))
        self.cancel_button = ttk.Button(bottom, text="Cancel", command=self.cancel_export, state="disabled")
        self.cancel_button.grid(row=0, column=1, sticky="w")

        ttk.Label(bottom, textvariable=self.status_text).grid(row=1, column=0, columnspan=2, sticky="w", pady=(8, 0))
        self.progress = ttk.Progressbar(bottom, mode="determinate")
        self.progress.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        ttk.Label(bottom, textvariable=self.progress_text).grid(row=3, column=0, columnspan=2, sticky="w", pady=(6, 0))

    def log(self, message: str) -> None:
        self.log_text.insert("end", message + "\n")
        self.log_text.see("end")

    def choose_files(self) -> None:
        paths = filedialog.askopenfilenames(
            title="Choose FITS files",
            filetypes=[("FITS files", "*.fits *.fit *.fits.gz *.fz"), ("All files", "*.*")],
        )
        if not paths:
            return
        self.file_paths = sorted(Path(p) for p in paths)
        self.refresh_file_list()
        self.inspect_files()

    def choose_folder(self) -> None:
        folder = filedialog.askdirectory(title="Choose folder with FITS files")
        if not folder:
            return
        root = Path(folder)
        patterns = ("*.fits", "*.fit", "*.fits.gz", "*.fz")
        found: list[Path] = []
        for pattern in patterns:
            found.extend(root.glob(pattern))
        self.file_paths = sorted(set(found))
        self.refresh_file_list()
        self.inspect_files()

    def clear_files(self) -> None:
        self.file_paths = []
        self.file_hdu_info.clear()
        self.common_hdus.clear()
        self.file_listbox.delete(0, "end")
        self.file_count_label.config(text="No files selected")
        self.hdu_combo["values"] = []
        self.selected_hdu.set("")
        self.info_text.delete("1.0", "end")
        self.status_text.set("Choose one or more FITS files to begin.")

    def refresh_file_list(self) -> None:
        self.file_listbox.delete(0, "end")
        for path in self.file_paths:
            self.file_listbox.insert("end", str(path))
        self.file_count_label.config(text=f"{len(self.file_paths)} file(s) selected")

    def default_output_name(self, suffix: str) -> str:
        if not self.file_paths:
            return f"batch_export{suffix}"
        stem = self.file_paths[0].name
        for ending in (".fits.gz", ".fits", ".fit", ".fz"):
            if stem.endswith(ending):
                stem = stem[: -len(ending)]
                break
        stem = stem.rstrip("0123456789_") or stem
        if self.combine_files.get():
            return f"{stem}_combined{suffix}"
        return f"{stem}{suffix}"

    def make_unique_path(self, path: Path) -> Path:
        if not path.exists():
            return path
        name = path.name
        if name.endswith(".csv.gz"):
            base = name[:-7]
            ext = ".csv.gz"
        else:
            base = path.stem
            ext = path.suffix
        counter = 2
        while True:
            candidate = path.parent / f"{base}_{counter}{ext}"
            if not candidate.exists():
                return candidate
            counter += 1

    def choose_output(self) -> None:
        suffix = ".csv.gz" if self.compress_output.get() else ".csv"
        initial = self.default_output_name(suffix)
        path = filedialog.asksaveasfilename(
            title="Choose CSV output",
            defaultextension=suffix,
            initialfile=initial,
            filetypes=[("CSV", "*.csv"), ("Gzip CSV", "*.csv.gz"), ("All files", "*.*")],
        )
        if path:
            self.output_path.set(path)

    def inspect_files(self) -> None:
        self.file_hdu_info.clear()
        self.common_hdus.clear()
        self.info_text.delete("1.0", "end")

        if not self.file_paths:
            self.status_text.set("No files selected.")
            return

        self.status_text.set("Inspecting FITS files…")
        self.log(f"Inspecting {len(self.file_paths)} FITS file(s)")

        try:
            for path in self.file_paths:
                with fits.open(path, memmap=True) as hdul:
                    entries: list[dict] = []
                    self.info_text.insert("end", f"File: {path.name}\n")
                    for idx, hdu in enumerate(hdul):
                        name = getattr(hdu, "name", f"HDU{idx}") or f"HDU{idx}"
                        if getattr(hdu, "data", None) is not None and hasattr(hdu.data, "dtype") and getattr(hdu.data.dtype, "names", None):
                            cols = list(hdu.data.dtype.names)
                            rows = len(hdu.data)
                            entries.append({"index": idx, "name": name, "rows": rows, "columns": cols})
                            self.info_text.insert(
                                "end",
                                f"  #{idx} {name}: {rows:,} rows | {len(cols)} columns\n"
                                f"    columns: {', '.join(cols)}\n",
                            )
                    self.info_text.insert("end", "\n")
                    self.file_hdu_info[path] = entries

            self.compute_common_hdus()
            if not self.common_hdus:
                self.status_text.set("No common table HDUs found across the selected files.")
                self.hdu_combo["values"] = []
                self.selected_hdu.set("")
                return

            combo_values = [
                f"#{item['index']} — {item['name']} ({item['file_count']} files, {len(item['columns'])} common cols)"
                for item in self.common_hdus
            ]
            self.hdu_combo["values"] = combo_values
            self.hdu_combo.current(0)
            self.selected_hdu.set(combo_values[0])
            self.on_hdu_selected()

            if not self.output_path.get():
                suffix = ".csv.gz" if self.compress_output.get() else ".csv"
                self.output_path.set(str(self.file_paths[0].with_name(self.default_output_name(suffix))))

            self.status_text.set("Batch FITS files ready.")
        except Exception as exc:
            messagebox.showerror("FITS error", f"Could not inspect FITS files:\n\n{exc}")
            self.status_text.set("Failed to inspect FITS files.")

    def compute_common_hdus(self) -> None:
        if not self.file_hdu_info:
            return
        files = list(self.file_hdu_info)
        first_entries = self.file_hdu_info[files[0]]
        for entry in first_entries:
            idx = entry["index"]
            matching: list[dict] = []
            columns_intersection = set(entry["columns"])
            same_name = entry["name"]
            for path in files:
                match = next((item for item in self.file_hdu_info[path] if item["index"] == idx and item["name"] == same_name), None)
                if match is None:
                    break
                matching.append(match)
                columns_intersection &= set(match["columns"])
            else:
                self.common_hdus.append(
                    {
                        "index": idx,
                        "name": same_name,
                        "columns": sorted(columns_intersection),
                        "file_count": len(matching),
                        "rows_by_file": [m["rows"] for m in matching],
                    }
                )

    def current_common_hdu(self) -> dict | None:
        idx = self.hdu_combo.current()
        if idx < 0 or idx >= len(self.common_hdus):
            return None
        return self.common_hdus[idx]

    def on_hdu_selected(self) -> None:
        info = self.current_common_hdu()
        if not info:
            return
        self.log(
            f"Selected common HDU #{info['index']} ({info['name']}) across {info['file_count']} file(s)"
        )
        if not self.columns_text.get().strip():
            self.apply_viewer_preset()

    def can_derive_z(self, columns: list[str]) -> bool:
        return self._choose_derived_z_source(columns, self.derived_z_source.get()) is not None

    def apply_viewer_preset(self) -> None:
        info = self.current_common_hdu()
        if not info:
            return
        upper_map = {c.upper(): c for c in info["columns"]}
        picks: list[str] = []
        for group in (
            COLUMN_ALIASES["RA"],
            COLUMN_ALIASES["DEC"],
            COLUMN_ALIASES["Z"],
        ):
            for candidate in group:
                if candidate in upper_map:
                    picks.append(upper_map[candidate])
                    break
        picked_upper = {p.upper() for p in picks}
        if not picked_upper.intersection(COLUMN_ALIASES["Z"]) and self.can_derive_z(info["columns"]):
            picks.append("Z")
        if picks:
            self.columns_text.set(",".join(picks))
            self.log(f"Applied viewer preset: {', '.join(picks)}")
        else:
            self.columns_text.set("")
            self.log("Viewer preset not found; using all common columns if export starts.")

    def validate_inputs(self) -> tuple[bool, str]:
        if not self.file_paths:
            return False, "Choose one or more FITS files first."
        if not self.current_common_hdu():
            return False, "Choose a common table HDU first."
        if not self.output_path.get().strip():
            return False, "Choose an output CSV file."
        try:
            if int(self.row_limit.get()) < 0:
                return False, "Row limit must be 0 or greater."
            if int(self.sample_step.get()) < 1:
                return False, "Sample step must be at least 1."
            if int(self.chunk_size.get()) < 1000:
                return False, "Chunk size should be at least 1000."
        except ValueError:
            return False, "Row limit, sample step, and chunk size must be integers."
        return True, ""

    def create_export_job(self) -> ExportJob:
        info = self.current_common_hdu()
        assert info is not None

        output_path = self.make_unique_path(Path(self.output_path.get()))
        compress_output = self.compress_output.get() or output_path.name.lower().endswith(".gz")
        selected_columns = tuple(c.strip() for c in self.columns_text.get().split(",") if c.strip())

        return ExportJob(
            file_paths=tuple(self.iter_selected_files()),
            hdu_index=int(info["index"]),
            hdu_name=str(info["name"]),
            common_columns=tuple(info["columns"]),
            selected_columns=selected_columns,
            row_limit=int(self.row_limit.get()),
            sample_step=int(self.sample_step.get()),
            chunk_size=int(self.chunk_size.get()),
            output_path=output_path,
            compress_output=compress_output,
            include_header=self.include_header.get(),
            combine_files=self.combine_files.get(),
            skip_missing_columns=self.skip_missing_columns.get(),
            add_derived_z=self.add_derived_z.get(),
            derived_z_source=self.derived_z_source.get(),
            export_point_cloud=self.export_point_cloud.get(),
        )

    def start_export(self) -> None:
        ok, message = self.validate_inputs()
        if not ok:
            messagebox.showwarning("Invalid settings", message)
            return
        if self.worker_thread and self.worker_thread.is_alive():
            return

        job = self.create_export_job()
        self.stop_requested.clear()
        self.progress["value"] = 0
        self.start_button.configure(state="disabled")
        self.cancel_button.configure(state="normal")
        self.status_text.set("Export started…")
        self.log("Starting batch export")

        self.worker_thread = threading.Thread(target=self.export_worker, args=(job,), daemon=True)
        self.worker_thread.start()

    def cancel_export(self) -> None:
        self.stop_requested.set()
        self.status_text.set("Cancellation requested…")
        self.log("Cancellation requested")

    def iter_selected_files(self) -> Iterable[Path]:
        return self.file_paths

    def export_worker(self, job: ExportJob) -> None:
        opener = gzip.open if job.compress_output else open
        written_total = 0

        try:
            total_estimated = 0
            for path in job.file_paths:
                with fits.open(path, memmap=True) as hdul:
                    table = hdul[job.hdu_index].data
                    total_rows = len(table)
                    eligible_rows = (total_rows + job.sample_step - 1) // job.sample_step
                    total_estimated += eligible_rows
            if job.row_limit > 0:
                total_estimated = min(total_estimated, job.row_limit)
            self.progress_queue.put(("set_max", max(total_estimated, 1)))

            if job.combine_files:
                with opener(job.output_path, "wt", newline="", encoding="utf-8") as fh:
                    writer = csv.writer(fh)
                    header_written = False
                    for file_index, path in enumerate(job.file_paths, start=1):
                        if self.stop_requested.is_set():
                            raise InterruptedError("Export cancelled by user.")
                        result = self._export_one_file(
                            job=job,
                            path=path,
                            writer=writer,
                            header_written=header_written,
                            written_total=written_total,
                        )
                        written_total = result.written_total
                        header_written = header_written or result.header_written
                        self.progress_queue.put(("log", f"Finished file {file_index}/{len(job.file_paths)}: {path.name}"))
                        if job.row_limit > 0 and written_total >= job.row_limit:
                            break
                self.progress_queue.put(("done", f"Finished. Wrote {written_total:,} rows to {job.output_path}"))
            else:
                base = job.output_path
                for file_index, path in enumerate(job.file_paths, start=1):
                    if self.stop_requested.is_set():
                        raise InterruptedError("Export cancelled by user.")
                    if job.row_limit > 0 and written_total >= job.row_limit:
                        break
                    file_output = self.make_unique_path(self._per_file_output_path(base, path, job.compress_output))
                    with opener(file_output, "wt", newline="", encoding="utf-8") as fh:
                        writer = csv.writer(fh)
                        result = self._export_one_file(
                            job=job,
                            path=path,
                            writer=writer,
                            header_written=False,
                            written_total=written_total,
                        )
                        written_total = result.written_total
                    self.progress_queue.put(("log", f"Wrote {result.rows_written:,} rows to {file_output.name}"))
                self.progress_queue.put(("done", f"Finished. Wrote per-file CSV exports next to {job.output_path}"))
        except InterruptedError as exc:
            self.progress_queue.put(("cancelled", str(exc)))
        except Exception as exc:
            self.progress_queue.put(("error", str(exc)))

    def _per_file_output_path(self, base: Path, source: Path, compress_output: bool) -> Path:
        suffix = ".csv.gz" if compress_output else ".csv"
        stem = source.name
        for ending in (".fits.gz", ".fits", ".fit", ".fz"):
            if stem.endswith(ending):
                stem = stem[: -len(ending)]
                break
        return base.with_name(f"{stem}{suffix}")

    def _find_column(self, requested_name: str, available_columns: list[str]) -> str | None:
        upper_available = {c.upper(): c for c in available_columns}
        requested_upper = requested_name.upper()
        if requested_upper in upper_available:
            return upper_available[requested_upper]
        for candidate in COLUMN_ALIASES.get(requested_upper, ()):
            if candidate in upper_available:
                return upper_available[candidate]
        return None

    def _choose_derived_z_source(self, available_columns: list[str], preference: str) -> str | None:
        upper_available = {c.upper(): c for c in available_columns}
        pref = preference.upper()
        if pref == "VCMB":
            return upper_available.get("VCMB")
        if pref == "HV":
            return upper_available.get("HV")
        return upper_available.get("VCMB") or upper_available.get("HV")

    def _build_column_specs(
        self,
        *,
        requested_columns: tuple[str, ...],
        common_columns: tuple[str, ...],
        available_columns: list[str],
        add_derived_z: bool,
        derived_z_source: str,
    ) -> tuple[list[ColumnSpec], list[str]]:
        effective_columns = list(requested_columns) or list(common_columns)
        specs: list[ColumnSpec] = []
        missing: list[str] = []

        for requested in effective_columns:
            source_name = self._find_column(requested, available_columns)
            if source_name is not None:
                specs.append(ColumnSpec(output_name=requested, source_name=source_name))
                continue

            requested_upper = requested.upper()
            if add_derived_z and requested_upper in DERIVED_Z_REQUESTS:
                velocity_source = self._choose_derived_z_source(available_columns, derived_z_source)
                if velocity_source is not None:
                    specs.append(
                        ColumnSpec(
                            output_name=requested,
                            source_name=velocity_source,
                            derive_from_velocity=True,
                        )
                    )
                    continue

            missing.append(requested)

        return specs, missing

    def _row_value(self, row: object, spec: ColumnSpec) -> object:
        if spec.derive_from_velocity:
            source_value = row[spec.source_name]
            if hasattr(source_value, "tolist"):
                source_value = source_value.tolist()
            if isinstance(source_value, bytes):
                source_value = source_value.decode("utf-8", errors="replace")
            try:
                return float(source_value) / LIGHT_SPEED_KM_S
            except Exception:
                return math.nan

        value = row[spec.source_name]
        if hasattr(value, "tolist"):
            value = value.tolist()
        if isinstance(value, bytes):
            value = value.decode("utf-8", errors="replace")
        return value

    def _point_cloud_row(self, row: object, specs_by_output: dict[str, ColumnSpec]) -> list[float] | None:
        try:
            ra = float(self._row_value(row, specs_by_output["RA"]))
            dec = float(self._row_value(row, specs_by_output["DEC"]))
            redshift = float(self._row_value(row, specs_by_output["Z"]))
        except Exception:
            return None
        if not all(math.isfinite(value) for value in (ra, dec, redshift)):
            return None

        distance_mpc = comoving_distance_mpc(redshift)
        x, y, z = spherical_to_cartesian(ra, dec, distance_mpc)
        return [x, y, z, distance_mpc, redshift]

    def _export_one_file(
        self,
        *,
        job: ExportJob,
        path: Path,
        writer: csv.writer,
        header_written: bool,
        written_total: int,
    ) -> FileExportResult:
        with fits.open(path, memmap=True) as hdul:
            table = hdul[job.hdu_index].data
            if table is None or not getattr(table.dtype, "names", None):
                raise ValueError(f"Selected HDU does not contain a table in {path.name}.")

            available_columns = list(table.dtype.names)
            requested_columns = ("RA", "DEC", "Z") if job.export_point_cloud else job.selected_columns
            common_columns = () if job.export_point_cloud else job.common_columns
            column_specs, missing = self._build_column_specs(
                requested_columns=requested_columns,
                common_columns=common_columns,
                available_columns=available_columns,
                add_derived_z=job.add_derived_z,
                derived_z_source=job.derived_z_source,
            )
            if missing:
                message = f"Columns not found in {path.name}: {', '.join(missing)}"
                if job.skip_missing_columns:
                    self.progress_queue.put(("log", f"Skipping file. {message}"))
                    return FileExportResult(written_total=written_total, rows_written=0, header_written=False)
                raise ValueError(message)

            wrote_header = False
            if job.include_header and not header_written:
                if job.export_point_cloud:
                    writer.writerow(["X", "Y", "Z", "DISTANCE_MPC", "REDSHIFT"])
                else:
                    writer.writerow([spec.output_name for spec in column_specs])
                wrote_header = True

            total_rows = len(table)
            self.progress_queue.put(("log", f"Reading {path.name}: {total_rows:,} rows"))
            if job.export_point_cloud:
                self.progress_queue.put(("log", f"Exporting point cloud coordinates from RA/DEC/Z in {path.name}"))
            for spec in column_specs:
                if spec.derive_from_velocity:
                    self.progress_queue.put(("log", f"Deriving {spec.output_name} from {spec.source_name} in {path.name}"))
            buffer: list[list[object]] = []
            rows_written = 0
            specs_by_output = {spec.output_name.upper(): spec for spec in column_specs}

            for start in range(0, total_rows, job.sample_step * job.chunk_size):
                if self.stop_requested.is_set():
                    raise InterruptedError("Export cancelled by user.")
                stop = min(total_rows, start + job.sample_step * job.chunk_size)
                for row_index in range(start, stop, job.sample_step):
                    if job.row_limit > 0 and written_total >= job.row_limit:
                        break
                    row = table[row_index]
                    if job.export_point_cloud:
                        out_row = self._point_cloud_row(row, specs_by_output)
                        if out_row is None:
                            continue
                    else:
                        out_row = [self._row_value(row, spec) for spec in column_specs]
                    buffer.append(out_row)
                    written_total += 1
                    rows_written += 1
                if buffer:
                    writer.writerows(buffer)
                    buffer.clear()
                self.progress_queue.put(("progress", written_total))
                self.progress_queue.put(("status", f"Exported {written_total:,} rows total"))
                if job.row_limit > 0 and written_total >= job.row_limit:
                    break
        return FileExportResult(
            written_total=written_total,
            rows_written=rows_written,
            header_written=wrote_header or rows_written > 0,
        )

    def _poll_queue(self) -> None:
        try:
            while True:
                kind, payload = self.progress_queue.get_nowait()
                if kind == "log":
                    self.log(str(payload))
                elif kind == "status":
                    self.status_text.set(str(payload))
                    self.progress_text.set(str(payload))
                elif kind == "set_max":
                    self.progress.configure(maximum=int(payload))
                    self.progress["value"] = 0
                elif kind == "progress":
                    self.progress["value"] = int(payload)
                    self.progress_text.set(f"Processed {int(payload):,} rows")
                elif kind == "done":
                    self.status_text.set(str(payload))
                    self.progress_text.set(str(payload))
                    self.log(str(payload))
                    self.start_button.configure(state="normal")
                    self.cancel_button.configure(state="disabled")
                    messagebox.showinfo("Export complete", str(payload))
                elif kind == "cancelled":
                    self.status_text.set(str(payload))
                    self.progress_text.set(str(payload))
                    self.log(str(payload))
                    self.start_button.configure(state="normal")
                    self.cancel_button.configure(state="disabled")
                elif kind == "error":
                    self.status_text.set("Export failed.")
                    self.progress_text.set(str(payload))
                    self.log(f"Error: {payload}")
                    self.start_button.configure(state="normal")
                    self.cancel_button.configure(state="disabled")
                    messagebox.showerror("Export failed", str(payload))
        except queue.Empty:
            pass
        finally:
            self.root.after(100, self._poll_queue)


def main() -> None:
    root = tk.Tk()
    try:
        ttk.Style().theme_use("clam")
    except tk.TclError:
        pass
    app = BatchFitsToCsvApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
