# Logo

| File | Use |
|---|---|
| `icon.svg`, `icon-512.png` | The mark: a winged review comment carrying a diff. |
| `../../extension/media/icon.png` | VS Code Marketplace icon (256×256, set as `icon` in `extension/package.json`). |
| `banner.png` | Hermes plugin catalog image (1200×600; catalog cards show it at 2:1). Point the catalog entry's `image` at its `raw.githubusercontent.com` URL, pinned to a commit. |
| `social-preview.png` | GitHub social preview (1280×640): Settings → General → Social preview. |

`banner.svg` is the source of `banner.png`. It uses the Bahnschrift and Cascadia Code fonts, so
render it where those are installed (`rsvg-convert -w 1200 -h 600 banner.svg -o banner.png`);
the PNG is the file to publish.
