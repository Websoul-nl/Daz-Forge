# Daz Forge User Manual

## What Daz Forge Does

Daz Forge is a Windows desktop tool for preparing DAZ Studio content packages.

Current tools:

- Full Product: drop an installed DSX or ZIP once, review its contents, and export the supported conversion or repack the original files.
- DIM Packager: scan a product folder or ZIP, or gather a product from an installed Runtime/Support DSX, review Smart Content metadata, and build a DIM-style ZIP.
- Pose Converters: convert poses between Genesis 8 and Genesis 9 and package the result.
- Character Conversion: convert supported Genesis 8 and 8.1 material presets to Genesis 9 and export a rig-fitting script for an existing Genesis 9 morph.
- Optional model suggestions: ask a local LM Studio or Ollama model for metadata suggestions.

The app is intentionally early-stage. Always test a generated DIM package in a clean DAZ library before sharing it.

## Requirements

- Windows.
- Python 3.12 or newer.
- PySide6.
- DAZ Install Manager for installing the generated DIM zips.
- Optional: LM Studio or Ollama if you want model-assisted metadata suggestions.

## First Setup

From the project folder, create a virtual environment if one is not already present:

```powershell
python -m venv .venv
```

Install dependencies:

```powershell
.\.venv\Scripts\python.exe -m pip install -U pip
```

```powershell
.\.venv\Scripts\python.exe -m pip install -e .
```

If editable install is not available in your environment, install PySide6 and NumPy directly:

```powershell
.\.venv\Scripts\python.exe -m pip install PySide6 numpy
```

## Starting Daz Forge

Use either start script from the project folder:

```powershell
& ".\Start Daz Forge.ps1"
```

or double-click:

```text
Start Daz Forge.bat
```

On the first launch, **Forge Setup** offers three steps: connect DAZ Studio
or add content library folders manually; choose the default export folder;
and optionally confirm DIM's downloads folder. From the last step, **Open
Settings** finishes setup and takes you to **Prepare Forge**. Skin conversion
uses one prepared atlas per source profile: **2K** prepares faster and takes
less disk space; **4K** gives finer UV remapping but takes longer and uses
more space. This choice sets atlas resolution, not the size of every exported
texture. **Skip for now** takes you to Full Product without applying setup
choices. Check **Don't show at startup**
to stop the prompt. **Settings > Run Setup Wizard** reopens it at any time.
You do not need to prepare a Genesis profile just to repackage a ZIP.

Use the **?** button at the top right or press **F1** for the current tool's
help. The cog next to it opens Settings.

## Development Data

`.codex-local` is scratch space. Forge and the standard tests do not read it.
Use `--data-dir` to keep development settings and prepared atlases outside the
checkout, separate from the installed build's data.

The standard pose tests use the small Websoul **Mother sitting** fixture in
`tests/fixtures` and generate their own test ZIPs and sidecars. The optional
Road Trip calibration comparison requires both
`IM00083577-01_RoadTripPosesforGenesis8Female.zip` and `Road Trip 01 G9.duf`
in a separate folder set through `DAZ_FORGE_SAMPLES`. Do not commit either
Road Trip file.

## Drop A Product

1. On **Full Product**, drop a ZIP or a DSX from an installed library's
   `Runtime/Support` folder, or use **Browse**. During inspection, Forge shows
   neighboring manifests checked separately from files resolved for the
   selected product. **Stop** cancels the inspection without keeping a partial
   review. ZIP inspection does not extract the archive.
2. Choose **Repack as-is** for a package of the original owned files, or
   **Convert** for all supported content. Expand a category in **Product
   contents** to inspect its shapes, surfaces, or presets. **Export notes**
   explains what is included and why separate meshes, such as wings or tails,
   are left out. The list is read-only.
   A source UV you confirm is only used for presets that did not identify their
   UVs. Use **Character** for a single skin or a skin-only export.
3. Edit the **Product name** before exporting. A confirmed G8-to-G9
   conversion can suggest **Darius 9** for **Darius 8**. **Product details**
   lets you edit the output store, vendor, artists, and product image without
   changing the source metadata. A repack keeps the original install
   identity when available; a conversion uses a separate identity.
4. Click **Package as-is** or **Export Product**. Open the export folder or `Review.json` to see
   what was copied, converted, or needs attention. When a product has both poses
   and materials to convert, Forge writes separate DIM ZIPs in the same export folder.
   The report records both the source metadata and the output identities.

Forge automatically splits DIM archives at 2 GB into separate numbered ZIPs.
Install every part, in order, into the same DAZ library. The parts share one
product identity, and the final ZIP carries the Smart Content metadata for
the whole product. **Send ZIPs to DIM** copies all the parts. When replacing a
previous oversized export in DIM's downloads folder, move the old ZIP and
its matching download `.dsx` aside before copying the new parts.

Multi-skin exports keep each full skin in a distinct folder, grouped by the
source material family. Partial variants in a family are converted with a
reference skin from that family, rather than applied to every skin. Shared
variants are converted once with a reference base. Identical generated maps
are shared in the ZIP. **Review.json** lists presets that were blocked,
skipped, or could not be converted.

When a skin task needs a Genesis profile, its **Prepare** action takes you
to that profile in Settings. Confirm **Prepare Forge**, then return to
Full Product. If a library is missing, use **Open Setup** to check your mappings.

**Copy only** means the original assets are eligible for a repack, not that
Forge can convert their geometry or shaders. Reviewed Genesis 9 shape presets
are included with the skins. **DAZ handoff** means the product's shapes still
need a reviewed fit. The rigging utility under **Character > Advanced** can
work with an imported G9 morph, but doesn't create the converted shape or
character-specific JCMs. A missing file can block a full repack. Forge never
changes the installed files and does not overwrite previous Product exports.
ZIP inputs support repacking and supported pose conversion. To convert a
skin from a ZIP, install it and drop the product's DSX instead.

Use **Character Conversion** for materials only; that export leaves out
fitted beard and eyebrow wearables and their color presets. Use the other
specialist tabs for pose-only conversions, loose folders, detailed Smart
Content review, or UV and rigging workflows.

## Settings And Defaults

Daz Forge creates `config/settings.json` if it does not exist.

Open Settings with the cog at the top right. Use the back arrow to return
to your previous tool without losing your edits. Settings includes:

- the DAZ Studio instance whose library mappings Forge uses
- extra content library folders under **Advanced settings**
- a shared **Export folder**
- optional **DIM downloads** for sending completed ZIPs to Install Manager
- default store and DIM prefix
- next product number
- LM Studio and Ollama URLs

Each export shows **Saving to** beside its action. **Change** sets a folder
for this source only; **Use default export folder** clears the override.
Without a configured default, Forge uses a nearby `Daz Forge Exports`
folder outside the input folder or the installed DSX's library.
**Send ZIP to DIM** copies completed packages without moving reports or
staging files and will not overwrite a ZIP already in DIM downloads.
Set **DIM downloads** to the Downloads folder already configured in DAZ
Install Manager, whether it is the standard location or a custom folder.
Forge does not change DIM's preferences.

Choose your DAZ Studio release or saved named instance and click **Connect**.
The **Executable** field shows the selected installation's path. If Forge
misses an installation, paste its full executable path or use **Browse** to
select it, then click **Connect**. A custom executable uses that installation's
default instance; choose a detected named instance to use its separate mappings.
Forge saves the executable after a successful connection.
Forge starts a separate background DAZ Studio session to read that instance's
saved library mappings in order and check that DAZ can find the base figures,
UV sets, stock Genesis 8 clones, and optional Anatomical Elements and PBRSkin
shader. It does not load or change your open scene or save to your normal DAZ
settings. After changing your DAZ mappings, use **Check Setup** to refresh them.

Forge keeps the last successful mapping list so you can work offline. Extra
folders under **Manual libraries** in **Advanced settings** are searched after the DAZ
mappings. To use only those folders, select **Manual libraries** and click **Save**.
Both conversion tabs use the first listed library containing the Genesis 9
base mesh and Base Multi UDIM UVs together. A previously saved Genesis 9
base library is carried into the indexed list the next time Settings loads.
Check Setup reports installed assets; it does not build transfer maps.

For base skin, choose a Genesis 8 or 8.1 Female/Male profile, select **2K**
or **4K**, and click **Prepare Forge**. Choose **native UVs** for a skin
authored on the Genesis 8.1 layout, or **G8 UVs** for a Genesis 8.1 skin
that uses the older layout. Preparation uses the chosen starter assets,
the matching stock G8 clone for Genesis 9, and Blender 4.3 or later.
Forge reads its saved calibration scene's stock asset references and runs
the bake in a separate background Blender process. No changes are made to
an open Studio scene or the DAZ libraries.
Choose **All profiles** to prepare every supported profile at the selected
resolution. If a profile cannot be prepared, Forge continues with the others.
Stop leaves completed jobs and any previous atlases in place.

Both conversion tabs match the detected figure and UV layout, prefer the
selected resolution, and use the other resolution only if it is the only
one prepared for that profile. One resolution per profile is enough.
During export, Forge fills coverage gaps on toe skin and toenails as separate
surfaces. For leg base color, it uses Blender and the installed stock figures
to match each toe to its source digit. Existing atlases remain usable and
are not rewritten. If that optional Blender pass cannot run, Forge still
repairs coverage and records the limitation in the export report.
**Check Prep** shows readiness for all profiles at both sizes, including
whether optional Anatomical Elements need to be prepared or refreshed.
Forge's calibration references use the stock Genesis figures, clones, UVs,
and matching accessories from your mapped DAZ libraries. A named character
is used only when it is the product you chose to convert, never as a shared
reference. If a stock component is missing, Forge reports or skips that
component instead of substituting a named character.
Prepare Forge also keeps verified accessory lookups when the data folder has
an `accessory-transfers` collection. Use the same profile folder names and
manifest format as a standard UV bundle; only the accessory files and their
SHA-256 entries are needed. Forge checks that they match the figure and UVs.
These private lookups are not part of the public app and are not baked by
Prepare Forge yet, even if the stock accessory meshes are installed.
Use the info button next to the status to see the atlas locations
and copy or open the cache folder. To back up the atlases, keep the whole
`prepared-uv` directory including its current pointer files. This is
`config/prepared-uv` in a source checkout or `data/prepared-uv` in the
standalone build. Preparation covers the four skin tiles and their
normal calibration. If the indexed libraries contain the matching stock
Genesis 8 and Genesis 9 Anatomical Elements, Prepare Forge can also build a
graft lookup for the chosen skin profile. For female profiles, Forge opens
a separate background DAZ Studio instance and evaluates its calibration
scene using the installed Genesis 9 base and clone. There is no file to pick.
The fit is temporary and is not included in exports. If the matching
Anatomical Elements are not installed, preparation still builds skin and normals.
If DAZ Studio cannot complete the fit, Forge keeps the previous atlas active.
Re-prepare older female atlases to use the fitted, welded mapping.
Exports using the fitted female atlas or the registered female-for-male
atlas also align the inner and outer folds. Base color, translucency,
ambient occlusion, and first-lobe roughness use the product's own maps
without changing the fitted UVs or the graft's join to the body.
Already prepared fitted and registered atlases do not need to be rebuilt
for this correction; re-export the materials.
Re-prepare older male atlases to use the stock welded rim, fold alignment,
and internal UV join correction at 2K or 4K. These corrections use each
product's own maps and preserve the color variation away from the joins.
For a product such as Pablo with a female graft option for Genesis 8.1
Male, prepare its Genesis 8.1 Male UV profile again with the stock
**Genesis 8 Female AE**, **Genesis 8.1 Female Genitalia for Male**, and
**Genesis 9 Female AE** assets available. Forge evaluates the regular
female fit and registers it to the stock graft for male. It preserves
the outer weld and does not change the existing male graft mapping.
For a Genesis 8.1 Female character with male graft materials, prepare the
matching Genesis 8.1 Female UV profile with **Genesis 8.1 Male Genitalia
for Female** and **Genesis 9 Male AE** installed. Its separate lookup
matches the female Body at the weld and uses the male graft's fold and
internal UV seam corrections. The source product must supply the graft
materials, using the stock male-for-female UV set.
Conversion packages material presets and textures, not DAZ
geometry. Fit the matching native G9 graft, apply the converted skin, then
apply the AE preset. Missing assets, custom UVs and unsupported map
channels are reported without stopping skin export. PBRSkin uses installed
native G9 graft detail normals when the installed atlas matches the graft
variant; source graft tangent-space normals are not transferred.
Preparation does not include eyes, lashes, mouth,
or nails. Skin texture resolution follows the input maps when exporting;
the welded female graft keeps at least the selected atlas resolution. Converted
color maps, including base color and translucency, default to quality-90 JPEG
when the transfer confirms that any alpha is just UV coverage. Data maps such
as bump, normal, roughness, and masks use lossless 8-bit PNG. So do emission
colors and maps with real transparency. Choose **Max quality (lossless PNG)** to keep converted
color maps lossless too. Neither option changes texture resolution.

For supported Genesis 8.1 Male beard and eyebrow wearables, **Product >
Convert** fits the attachments via the Genesis 9 male clone in a
separate DAZ Studio session. The DIM export contains the new fitted wearables
and their hierarchical materials. Select Genesis 9 to load the wearables
and to apply their colors. This keeps the original UVs and does not change
the installed product or your current DAZ scene. If Forge cannot verify a
converted wearable, it keeps the original fitted material preset and notes
the reason in the review report.

Default store is `LOCAL USER`. This is the safest choice for private packages because DAZ Studio can rewrite unknown custom stores to `LOCAL USER` if you edit and save product metadata inside DAZ.

Store catalog entries live in `config/stores.json`. The DIM package prefix and DAZ metadata store are separate concepts:

- DIM zip prefix: short code used in the zip filename.
- Store ID: value written into the support DSX metadata and support filename.

For example, a custom store can use a short DIM prefix but a longer Store ID.
Artist-specific store codes belong on the product metadata fields for the package you are building, not in global settings.

### Product Tokens

Daz Forge treats product identity as the combination of Store ID and Product token. The same product token can be reused under a different store.

When source Smart Content contains a product token, Daz Forge reuses that token by default. If no source token is available, Daz Forge assigns `next_product_number`, remembers the assignment in `config/product-tokens.json`, and increments the next number after a successful build.

`config/product-tokens.json` is local machine state and is ignored by git, like `config/settings.json`.

## DIM Packager Workflow

1. Open the `DIM Packager` tab.
2. Drop a product folder or ZIP, or choose **Browse**. The review panels
   appear after analysis.
3. Daz Forge scans user-facing files such as `.duf`, `.dsa`, `.dse`, and uncommon user-facing `.dsf` files.
4. Review the grid:
   - Content Type
   - Category
   - Compatibility Base
   - Compatibilities
   - Warnings
5. Edit fields directly in the grid where needed.
6. Set product metadata in the inspector:
   - Product name
   - Store
   - Prefix/code
   - Token
   - GUID
   - Artists
   - Product image
7. Click `Build Package`.
8. Install the generated zip with DAZ Install Manager.

Generated packages include:

- `Manifest.dsx`
- `Supplement.dsx`
- `Content/Runtime/Support/*.dsx`
- `Content/Runtime/Support/*.dsa`
- product image when selected
- product content files

Existing support files in the source are skipped and replaced with the newly generated support files.

DIM ZIPs created by Forge carry the archive comment `Packed with Daz Forge`.
It is a provenance note on the ZIP, not an installed file, texture mark, or
tracking identifier. Repackaging can remove it. It is not required attribution
and does not change the rights to the content.

## Gathering an Installed Product from DSX

Use this workflow when you only have a product's installed DAZ library and
want a redistributable **personal backup**/DIM-style package of its own files.

1. Open **DIM Packager** and drop a `Runtime/Support/*.dsx` file into the
   window or choose **Browse > Choose file**.
2. Click **Gather**.
3. Daz Forge reads `Assets` and `SupportAssets` from the DSX, resolves
   references in DSON DUF/DSF files (also gzip-compressed), and looks for
   referenced product-specific textures, morphs, and thumbnails.
4. Open the **Gathered Files** tab. Each path is classified:
   - **included:** the DSX declares it, or it is referenced in the product's
     own namespace without a conflicting other-product declaration;
   - **base:** protected DAZ Genesis base assets (excluded even if the DSX
     lists them);
   - **external:** another installed product claims ownership (excluded);
   - **unknown:** no reliable ownership evidence (excluded by default);
   - **missing:** file referenced but absent. Missing explicitly declared
     product files block packaging.
5. Review **Warnings**, especially inferred ownership, unknown references
   and script dependencies. Complete the usual Product and Selected File
   review and click **Build Package**.

The gathered-file review remains in the application; no extra JSON report is written next to the ZIP. The ZIP retains normal relative `Content/...` paths.

**Important limitations:** Static dependency traversal cannot execute DAZ
scripts or prove ownership from references alone. `SupportAssets` is often
more complete than `Assets`, but even a valid DSX may be incomplete. A
conservative built-in Genesis-base exclusion rule protects common base assets
without excluding all vendor morphs under `data/DAZ 3D`. A clean-library
installation test is still required; do not assume a warning-free gather means
the product is independent of other DAZ products.

The original product's ownership and redistribution rights are unchanged by
creating a DIM ZIP. Do not redistribute copyrighted files without permission.

## Product Images

Product images should be portrait-oriented. DAZ accepts many sizes, but a 3:4-ish image such as `570 x 740` generally looks better than the tiny default size.

If the source has a support image, Daz Forge can reuse it. Otherwise choose an image in the Product Image tab.

## Pose Converter Workflow

1. Open the `Pose Converters` tab.
2. Drop a pose product ZIP, folder, or installed DSX. Once Forge has the
   source, choose a conversion preset:
   - `Genesis 8 -> Genesis 9`
   - `Genesis 9 -> Genesis 8 Female`
   - `Genesis 9 -> Genesis 8 Male`
   - `Genesis 9 -> Genesis 8 Female + Male`
   - `Genesis 9 -> Genesis 8 Merged`
3. Check the suggested product name. Open **Package identity** if you need
   to edit store, token, or GUID.
4. Check **Saving to** and click **Convert Poses**. The result shows the
   converted and skipped counts and the location of the ZIP.

The converter:

- Finds pose `.duf` files under the selected source figure folders.
- Converts mapped Genesis 8 and Genesis 9 pose bone channels in the selected direction.
- Copies artists from the original support metadata when available.
- Preserves character/root translations and rotations.
- Copies matching `.duf.png` and `.tip.png` thumbnails.
- Builds a new DIM zip for the converted pose product.

For `Genesis 8 -> Genesis 9`, Genesis 8 Female and Genesis 8 Male source poses both land under `People/Genesis 9/Poses`. If matching Female and Male inputs would create the same output file, Daz Forge adds `_F` and `_M` suffixes.

For an installed product, select its DSX inside the library's `Runtime/Support` folder. The converter gathers that product's files, preserves its artists, product image and matching pose thumbnails, and creates a new converted DIM ZIP without changing the installed originals. Missing declared files or no poses matching the selected conversion direction block the build.

For Genesis 9 to Genesis 8, choose whether to create Female, Male, both separate target folders, or a merged `People/Genesis 8/Poses` output.

The converter is not a perfect substitute for a DAZ-authored converter. Test a few poses visually in DAZ Studio.

## Character

1. Drop an installed product DSX from its library's `Runtime/Support` folder
   onto **Character**, or browse to it. Forge finds the full-skin
   DUFs listed in the product. Choose one when there is more than one. Only
   the product's listed material variants are considered; missing presets
   and other full skins appear in the report.
2. To convert a loose full-skin DUF instead, drop or browse to it and
   optionally select its variant folder under **Advanced**. A preset may not
   declare its UVs; confirm the source UV only when known.
3. Confirm the character name and export destination. If Forge needs a
   Genesis 9 library or a source profile, use the displayed setup action.
   Click **Export Materials** when the task is ready. Select **Skin only**
   to export the chosen full skin and its maps, without separate makeup,
   accessory, or anatomy presets.

While Forge has a job running, stay on the active tab to see its progress.
**Full Product** and **Character** exports have a **Cancel** button. Forge
stops at a safe checkpoint, discards staged output, and keeps any previous
exports. While cancelling, let the current step finish before starting
another job.

Iray Uber is the primary export for an Uber source. Check **Also export
PBRSkin** for a second, approximate shader conversion. A PBRSkin source
offers PBRSkin only. Apply one full-skin preset at a time. The export
contains a private ZIP, the unpacked content, and `Review.json`. The
tab shows the review items as well. Exporting does not install content,
alter a DAZ scene, or overwrite an earlier export.

The standard UV routes cover G8 Base Female and Base Male and G8.1 Female
and Male on both legacy and native Base UVs. These are separate conversions,
not a combined skin texture. Forge uses the matching 2K bundle automatically
when installed. To use a private 4K bundle, inspect the source, then check
**Use a custom UV bundle**. **UV transfer override** accepts the collection
root or an individual conversion folder. If the default is missing, the
folder picker is available under **Advanced**. Older collections using root-level
`<generation> <UV>.json` manifests still work. Forge does not guess another UV.

Each conversion under `forge/material_converter/uv_transfers/` has a
`manifest.json` with local atlas paths. Files use `<part>_uv.npz` for lookups
and `<part>_tangent.npz` for optional Iray Uber source-normal calibration.
The G8.1 folder names distinguish `legacy` from `native`. See the
[UV bundle notes](../forge/material_converter/uv_transfers/README.md)
before packaging or distributing the data.

Forge preserves supported skin settings, uses native G9 detail for
PBRSkin, and retains source tangent normals for Uber only where a
verified calibration is available. It can output native LIE color
stacks and compatible eye, mouth, lash and tear material presets when
their transfers are present. Shape transfer, grafts, geometry shells
and other unsupported variants are not automatically converted; the
report lists affected inputs. Fix or compare flagged joins and settings
in DAZ before treating the conversion as final. There is no tuning panel
in this release.

Remapped textures use source-sized square outputs, up to 4096 pixels per side.
For example, a 2K color map stays 2K even if its normal map is 4K. When several
source maps contribute to one output, Forge uses the largest source so it
does not lose detail. A layered image uses the largest of its base and paint
layers for its shared canvas. Forge samples the source textures at the chosen
size; it does not enlarge a previously baked texture. `Review.json` lists the
exported map sizes.

### Fit an imported Genesis 9 shape

1. Import the converted OBJ as a new, editable morph on a fresh Genesis 9
   figure in Daz Studio. Use Base resolution at frame 0, with no pose,
   translation, animation, or other character shapes active. Set the new
   morph to 100% and select only the Genesis 9 figure root.
2. In **Character Conversion**, click **Export Rigging Script** and enter
   the morph's internal name or unique dial label. This is independent of
   the material source and export.
3. Run the exported `.dsa` in Daz Studio. It fits joint centers and endpoints
   while keeping the stock bend axes, links the fit to that morph dial,
   and checks the rig at 0%, 50%, and 100%. It refuses to overwrite an existing
   rig or reuse a morph that already has links. The scene and morph asset
   are not saved automatically. Daz Studio Undo may leave ERC links in
   place, so discard the test copy to abandon a successful fit.
4. Open the dated `*-review-*.json` next to the script. Check knee and elbow
   bends and a representative full-body pose before saving the morph asset.
   The rig step does not create character-specific JCMs, transfer skin
   weights, or convert the source shape.

## Optional Local AI

Daz Forge can ask a local model for metadata suggestions. This is optional.

The Windows app selects LM Studio at `http://127.0.0.1:1234/v1`. Enable its local server and use the installed model key `qwen3-4b`. The app loads the selected model explicitly and verifies its identity before accepting suggestions. Off disables model suggestions. An installed Ollama CLI no longer changes the default. The legacy Ollama adapter remains available to explicit integrations.

Model suggestions are shown as suggestions. You choose which ones to apply.

## DAZ Store Caveat

DIM can install metadata for custom stores, but DAZ Studio's Content DB Editor may not be able to resolve a custom store that is not registered in the local DAZ database. If you open and save such a product in DAZ, DAZ may rewrite the product to `LOCAL USER`.

For private packages, `LOCAL USER` is the safest store.

## Troubleshooting

If the app will not start:

- Confirm `.venv\Scripts\python.exe` exists.
- Reinstall dependencies.
- Start from PowerShell so you can read any error messages.

If a DIM package installs but the product image is missing:

- Confirm the package contains `Content/Runtime/Support/<support-name>.jpg` or `.png`.
- Confirm the support DSX contains a `SupportAssets` block.
- Rebuild the package after selecting a product image.

If DAZ shows the wrong store:

- Use `LOCAL USER`, or make sure that exact custom Store ID already exists in DAZ.
- Do not edit and save unknown-store products in DAZ unless you expect DAZ to rewrite the store.

If converted poses are offset incorrectly:

- Test whether the original pose used figure/root transforms or hip transforms.
- Rebuild with the latest Daz Forge version.
- Validate a few poses manually in DAZ Studio.
