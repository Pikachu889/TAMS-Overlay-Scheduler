# Third-Party Licenses and Attribution

TAMS Desktop (`v1.2.0`) is licensed under the [MIT License](LICENSE). The standalone Windows x64 executable (`TAMS.exe`) bundles the following open-source runtimes and libraries under their respective license terms.

## Bundled Runtime and Libraries (`TAMS.exe`)

| Component | Version | License | Notes / Source |
|---|---|---|---|
| Python (CPython) | `3.15.2` | PSF License Agreement | https://docs.python.org/3/license.html |
| PyInstaller | `6.22.3` | GPL v2+ with bootloader exception | Bootloader exception permits distributing standalone executables under any license |
| pywebview | `6.2.1` | BSD 3-Clause License | Desktop window wrapper |
| pythonnet | `3.2.1` | MIT License | .NET bridge used by `pywebview` on Windows |
| clr_loader | `0.3.1` | MIT License | CLR loader used by `pythonnet` |
| httpx | `0.29.0` | BSD 3-Clause License | Async HTTP client |
| httpcore | `1.0.9` | BSD 3-Clause License | HTTP transport used by `httpx` |
| anyio | `4.16.0` | MIT License | Async concurrency abstraction |
| certifi | `2026.11.20` | MPL-2.0 | Mozilla CA certificate bundle |
| h11 | `0.16.0` | MIT License | HTTP/1.1 protocol implementation |
| idna | `3.20` | BSD 3-Clause License | Internationalized domain name support |
| cffi | `2.1.1` | MIT License | Foreign function interface |
| bottle | `0.13.5` | MIT License | Bundled dependency of `pywebview` |
| typing_extensions | `4.16.0` | PSF-2.0 | Typing backports |

## External Host Runtime (Not Bundled)

- **Microsoft Edge WebView2 Runtime (Evergreen):** Not bundled inside `TAMS.exe`. When installed on the Windows host, `pywebview` uses it under Microsoft's WebView2 redistribution terms. When absent or unavailable offline, `TAMS.exe` automatically falls back to the user's default local web browser.

## Development and Evaluation Tools (Not Bundled)

Optional analysis and charting libraries used during source-tree experiments and image asset conversion (such as `matplotlib`, `Pillow`, and similar dev dependencies) are **not** bundled inside `TAMS.exe`.

## Machine-Readable Build Notice

The promoted Windows release directory (`dist/tams-desktop-1.2.0-windows-exe/`) also includes `THIRD_PARTY_LICENSES.txt`, generated at build time alongside `BUILD_MANIFEST.json` and `SHA256SUMS.txt`.
