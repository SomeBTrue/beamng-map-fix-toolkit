# BeamNG v0.41 Map-Fix Toolkit

Update older BeamNG.drive map mods for the v0.41 renderer. The toolkit reads a mod ZIP or an extracted mod folder and writes a separate, fixed copy. The original map is never modified unless you explicitly use `--in-place`.

## Symptoms

| Before | After |
| --- | --- |
| Orange **"NO TEXTURE"** placeholders on buildings, roads, props, or decals | Texture paths point to copies bundled with the map, with correct capitalization and file extensions |
| Trees, grass, and bark appear washed out or almost white | Color textures are exported as `*.color.png`, which BeamNG's Texture Cooker converts to BC7 sRGB |
| Leaves, grass, fences, and grates render as solid rectangular cards | Transparency is stored in a separate grayscale `opacityMap` |
| Errors such as "only RGB formats are supported" for uncompressed DDS textures | Unsupported 32-bit DDS textures are converted to PNG and references are updated |
| "Cannot re-declare" errors for duplicate forest items | Broken or identical duplicate forest declarations are removed |

## What it fixes

- Converts legacy `materials.cs` materials to Materials v1.5 `main.materials.json`. Foliage and cutouts get alpha testing; foliage is double-sided and uses subsurface shading. Tree and bush leaves also get a canopy ambient occlusion map. Blended surfaces such as decals retain alpha blending.
- Extracts alpha from the diffuse texture into an 8-bit grayscale `*_o.data.png`, because v1.5 does not use the diffuse texture's embedded alpha as opacity.
- Relinks references to vanilla levels that changed in v0.41, including `levels/Industrial`, `levels/small_island`, and `levels/east_coast_usa`, when a local copy exists. Also fixes legacy forest mesh paths.
- Makes bare and relative texture paths explicit, corrects capitalization, and adds missing file extensions.
- Converts unsupported uncompressed DDS textures to PNG.
- Removes duplicate forest declarations when one is broken or when the declarations are identical. Conflicting usable declarations are reported for manual review.
- Packs a separate mod ZIP, removes repository `mod_info/` metadata, and adds `(v0.41 Fixed)` to the level title.

Converted material definitions are removed from the legacy `materials.cs` file to prevent duplicate definitions. Terrain materials, sky and lighting effects, animated materials, and multi-layer materials are left in their original format by default.

## Install

Requires Python 3.10 or newer.

```bash
python -m venv .venv
```

Activate the virtual environment:

```bash
# Windows PowerShell
.venv\Scripts\Activate.ps1

# Linux / macOS
source .venv/bin/activate
```

Then install the dependencies:

```bash
python -m pip install -r requirements.txt
```

On Windows, you may need to use `py` instead of `python`.

## Quick start

The level name is the folder directly under `levels/` inside the mod, not necessarily the title shown in the game.

```bash
# Inspect without changing anything
python mapfix.py analyze MyMap.zip --level my_level --report before.report.json

# Fix and package in one step
python mapfix.py all MyMap.zip --level my_level -o MyMap_v041_Fixed.zip --report after.report.json
```

If the mod contains only one level, `--level` can be omitted. Input folders must be the root of the mod, containing `levels/`.

## Step-by-step usage

Use separate steps if you want to review or manually edit the map between them:

```bash
python mapfix.py analyze MyMap.zip --level my_level -v

# Fix paths, convert unsupported DDS files, and clean forest declarations
python mapfix.py textures MyMap.zip --level my_level -o work/my_level

# Convert materials in that working copy
python mapfix.py convert work/my_level --level my_level --in-place

# Verify and pack
python mapfix.py repack work/my_level --level my_level -o MyMap_v041_Fixed.zip
```

Working folders contain a `.mapfix-state.json` file that records conversions and the original archive order. Keep it while working; it is excluded from the final ZIP. By default, the toolkit refuses to overwrite existing output.

Run `python mapfix.py <command> --help` for all options.

## Controlling the conversion

By default, `auto` mode converts foliage, trunks in foliage folders, alpha-tested cutouts, and blended materials whose diffuse texture contains transparency. Blended road materials are left unchanged by default unless they are identified as decals, because many legacy road materials already load correctly. Other ordinary opaque materials are also left unchanged.

```bash
# Convert additional ordinary materials as well
python mapfix.py all MyMap.zip --level my_level -o fixed.zip --mode all

# Force or exclude individual materials
python mapfix.py all MyMap.zip --level my_level -o fixed.zip --force dirt_road_top --skip decorative_sign

# Repair existing v1.5 materials that still use legacy DDS colors or lack opacity maps
python mapfix.py all PreviouslyConverted.zip --level my_level -o fixed.zip --repair-existing
```

For more control, create an overrides file:

```json
{
  "dirt_road_top": "blend",
  "hedge_material": "foliage_tree",
  "some_sign": "skip"
}
```

Pass it with `--overrides overrides.json`. Available categories are `foliage_tree`, `foliage_ground`, `cutout`, `blend`, `opaque`, and `skip`.

### Missing and ambiguous assets

The toolkit does not guess when several different files could match a missing reference. Supply a manual mapping:

```json
{
  "missing_decal_a.dds": "levels/my_level/art/decals/replacement_a.dds"
}
```

Pass `--mapping mapping.json` to `analyze`, `textures`, `convert`, or `all`.

To replace missing diffuse textures only, add `--fallback generated` for a neutral gray checkerboard, or `--fallback replacement.png` to use an image you have the right to distribute. Fallbacks are applied by `textures` and `all`. Without this option, missing assets are only reported.

Use `--legacy-level other_level` to treat another vanilla level as changed. Use `--game-dir "path/to/BeamNG.drive"` to verify references against your installed game files. Without it, references to game assets are reported as unverified external references.

```bash
python mapfix.py all MyMap.zip --level my_level -o fixed.zip --game-dir "C:/Program Files (x86)/Steam/steamapps/common/BeamNG.drive"
```

## Analysis report

| Status | Meaning |
| --- | --- |
| `local` | The reference already points to the correct file in the mod |
| `fixed` | A local file was found; `textures` can rewrite the reference |
| `external` | A reference to the game or another level; verify with `--game-dir` or the game log |
| `stale` | A reference to a vanilla level changed in v0.41, with no local replacement found |
| `missing` | No matching file was found |
| `ambiguous` | Several different local files could match |

The analysis also lists unsupported DDS files, duplicate materials, forest problems, and materials selected for conversion.

## Manual checklist

### 1. Back up and inspect

- Keep a copy of the original map. Maps downloaded from the repository are usually in `mods\repo\` inside the BeamNG user folder.
- Load the original map and check `beamng.log` for the level name, `Failed to load`, and `Failed to create resource`. Errors (`|E|`) and warnings (`|W|`) help identify which missing assets are actually used.
- Run `analyze`. Determine which materials are used by terrain, ground cover, roads, decals, placed meshes, and forest objects before spending time on unused leftovers.

### 2. Fix assets and materials

- Run `textures`, then `convert`, or use `all`.
- For every remaining orange placeholder, look for the original texture inside the map first. Map authors often bundled copies of textures that the materials still reference through old vanilla paths.
- If the original cannot be found, choose a replacement with `--mapping`, or use `--fallback`. Note which surfaces use replacements.
- If a previous conversion produced pale foliage, rerun `convert --repair-existing`. In v1.5, legacy DX9 DDS color textures without an sRGB header can be sampled as linear data. Converted base colors should be 24-bit RGB `*.color.png` files.
- If leaves are solid rectangles, check that the material has a separate grayscale `opacityMap` and that `alphaTest` is enabled.
- Review warnings about duplicate or missing forest items. Remove a non-duplicate forest declaration only if you know its mesh is unavailable; `--remove-broken-forest` removes all such declarations automatically.
- Older terrain files, such as version 7 terrain, are normally upgraded by the game when loaded. Leave them alone unless the terrain looks wrong. Missing `items.level.json` files in empty MissionGroup folders and a missing minimap are harmless.

### 3. Verify and install

- Run `analyze` again on the working folder or packed ZIP. `repack --strict` refuses to pack when unresolved references remain; this may also stop on unused leftover materials.
- Close BeamNG completely, and check again immediately before installing.
- Copy the fixed ZIP to the user folder's `mods\` directory as a separate mod. Keep the original ZIP.
- Clear the level cache. In Windows PowerShell:

```bash
# Preview the folder that would be removed
python mapfix.py clear-cache --user-dir "$env:LOCALAPPDATA/BeamNG/BeamNG.drive/current" --level my_level
```

  On Linux, pass the corresponding BeamNG user folder. Add `--yes` to delete the cache. The command refuses to delete it while BeamNG is running.
- Start BeamNG. In Mod Manager, **disable the original mod and enable the fixed copy**. Both use the same level name, so only one should be active.
- The first load may take longer while BeamNG cooks the new textures. Drive around the map and check foliage, decals, buildings, and the game log.

## Limitations

- Material classification uses material flags, names, tags, and folder names. Check the converted map in-game and use overrides where needed.
- Legacy specular maps are not converted into roughness maps. Converted materials use nonmetallic surfaces with roughness of 0.85–0.90.
- The toolkit processes the selected level. Shared assets elsewhere in the mod can satisfy references, but shared definition files outside that level are not rewritten.
- Some older materials refer to assets that were never included in the map. These require a manual replacement or remain unchanged.

## Tests

The tests create a small synthetic map; no game or third-party map files are required.

```bash
python -m unittest discover -s tests -v
```

## License and sharing maps

The toolkit is available under the [MIT License](LICENSE). That license covers only this toolkit.

**Only redistribute a fixed map with the original author's permission.** This repository contains no map assets. Do not assume that fixing another person's mod gives you the right to upload it.
