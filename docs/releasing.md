# Windows Releases

Use the [repository download page](../README.md#download) as the stable
link. Include the following note in each GitHub release:

> **Free for personal and commercial use.** You may charge for your work,
> including character conversions, but you may not sell copies of Daz Forge
> or charge for access to Forge itself. Share the official download link.
> [Read the Daz Forge Free-Use License](https://github.com/Websoul-nl/Daz-Forge/blob/main/LICENSE.md).

Before sharing a Windows ZIP:

1. Include `LICENSE.md` alongside `Daz Forge.exe` and include the user
   manual. Verify the download and license links in the release notes.
2. Audit the actual bundled dependencies. Include their required notices,
   license texts and, where required, accompanying source or a compliant
   way to obtain it. For Qt/PySide6 under LGPL, also verify the shared
   library replacement requirements; Forge's license does not override
   those rights. See [Qt's licensing obligations](https://www.qt.io/development/open-source-lgpl-obligations).
3. Keep private settings, prepared atlases, and vendor assets out of the
   release. Confirm redistribution rights for everything included.
4. Extract a clean copy and start `Daz Forge.exe` with isolated settings.
   Do not replace the installed test build or ship any test exports.
