# Third-Party Notices

DUMB itself is licensed under the GNU General Public License version 3. See
[`LICENSE`](LICENSE). This file records notices for third-party components that
DUMB redistributes in its container image. It does not change those components'
licenses, grant trademark rights, or replace license files retained by package
managers and language runtimes.

## License and notice locations in the container

The image installs this file at:

```text
/usr/share/doc/dumb/THIRD_PARTY_NOTICES.md
```

DUMB also preserves license material supplied by its base image, operating
system packages, language runtimes, and Python packages. Common locations
include:

```text
/usr/share/doc/*/copyright
/usr/local/go/LICENSE
/usr/share/dotnet/LICENSE.txt
/usr/share/dotnet/ThirdPartyNotices.txt
*/site-packages/*.dist-info/licenses/
```

Those package-specific files remain authoritative for their corresponding
components and transitive dependencies.

---

## Tini

- Project: <https://github.com/krallin/tini>
- License: MIT
- Upstream license: <https://github.com/krallin/tini/blob/master/LICENSE>
- Note: DUMB uses the distribution package as its container init process. The
  packaged license notice is retained at `/usr/share/doc/tini/copyright`.

---

## Jellyfin FFmpeg and bundled Intel media drivers

- Projects: <https://github.com/jellyfin/jellyfin-ffmpeg>,
  <https://ffmpeg.org/>, <https://github.com/intel/media-driver>
- Licenses: GNU GPL version 3 or later for the bundled FFmpeg binaries, plus
  the component-specific terms recorded by the official package. The active
  build reports its license with `/usr/lib/jellyfin-ffmpeg/ffmpeg -L`.
- Note: AMD64 images install the official `jellyfin-ffmpeg8` package without
  Jellyfin Server or its web client. Its FFmpeg, FFprobe and Intel userspace
  media-driver bundle supports managed services such as Silo; it does not
  replace the system FFmpeg or install a host kernel driver.
- The package's authoritative copyright and license notices are retained at
  `/usr/share/doc/jellyfin-ffmpeg8/copyright`. Corresponding source and packaging
  are available from the official Jellyfin package repository and the project
  above; the installed package version is recorded during the image build.
- Intel OpenCL is supplied separately by the runtime packages below.

---

## Intel GPU OpenCL runtime packages

- Projects:
  <https://github.com/intel/compute-runtime>,
  <https://github.com/intel/intel-graphics-compiler>,
  <https://github.com/intel/gmmlib>
- Upstream licenses: MIT, with additional third-party notices supplied by each
  package and its compiler dependencies.
- Note: AMD64 images install Ubuntu's current and legacy Intel GPU OpenCL
  runtimes. Package-specific copyright and license material remains under
  `/usr/share/doc/intel-opencl-icd*/copyright`,
  `/usr/share/doc/libigc*/copyright`, `/usr/share/doc/libigdfcl*/copyright`
  and `/usr/share/doc/libigdgmm12/copyright`.

The distribution's generic ICD loader is
[ocl-icd](https://github.com/OCL-dev/ocl-icd), licensed under BSD-2-Clause,
with Apache-2.0 Khronos headers. Its authoritative notice is retained at
`/usr/share/doc/ocl-icd-libopencl1/copyright`. The diagnostic
[`clinfo`](https://github.com/Oblomov/clinfo) is covered by its distribution
copyright file at `/usr/share/doc/clinfo/copyright`.

These packages do not install a host GPU kernel driver or change the licenses
of the media servers that use them.

---

## Traefik

- Project: <https://github.com/traefik/traefik>
- License: MIT
- Upstream license: <https://github.com/traefik/traefik/blob/v3.6.6/LICENSE.md>
- Note: DUMB redistributes the Traefik executable. The full upstream notice
  from the default v3.6.6 release is reproduced below and is included in
  the image through this file.

```text
The MIT License (MIT)

Copyright (c) 2016-2020 Containous SAS; 2020-2025 Traefik Labs

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in
all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
THE SOFTWARE.
```

---

## dmbdb

- Project: <https://github.com/I-am-PUID-0/dmbdb>
- License: GNU General Public License version 3 only
- Upstream license:
  <https://github.com/I-am-PUID-0/dmbdb/blob/main/LICENSE>
- Note: DUMB redistributes the compiled dmbdb frontend in its container image.
  The complete corresponding source is available from the upstream repository.

---

## mediastorm

- Project: <https://github.com/godver3/mediastorm>
- Upstream license declaration: MIT in the project README
- Maintainer review: the upstream repository does not currently publish a
  standalone license file containing the applicable license text.
- Note: the DUMB-installed mediastorm runtime also includes Deno (MIT), yt-dlp
  (Unlicense), and the upstream Iroh bridge and their transitive dependencies.
  Python package license files remain under
  `/mediastorm/runtime/python-venv/` where supplied by their distributions.

---

## AIOStreams

- Project: <https://github.com/Viren070/AIOStreams>
- Upstream license declarations: the repository `LICENSE` file and official
  OCI image label identify GNU General Public License version 3, while the root
  `package.json` currently declares MIT.
- Maintainer review: upstream should clarify this metadata conflict; DUMB does
  not choose or invent replacement terms.
- Note: DUMB installs the complete `/app` runtime from the official
  multi-architecture OCI image. The upstream license file is retained at
  `/aiostreams/runtime/LICENSE`, alongside the bundled production dependencies.

---

## Navidrome

- Project: <https://github.com/navidrome/navidrome>
- License: GNU General Public License version 3 only
- Upstream license: <https://github.com/navidrome/navidrome/blob/master/LICENSE>
- Note: the optional managed installer downloads the official Linux release
  directly from Navidrome and retains the release contents under its configured
  runtime directory, normally `/opt/navidrome`. Navidrome is installed only
  when selected and is not bundled in the DUMB image.

---

## Kavita

- Project: <https://github.com/Kareadita/Kavita>
- License: GNU General Public License version 3
- Upstream license: <https://github.com/Kareadita/Kavita/blob/develop/LICENSE>
- Note: the optional managed installer downloads the official Linux release
  directly from Kavita and retains its `LICENSE.txt` in the configured runtime
  directory, normally `/opt/kavita`. Kavita is installed only when selected and
  is not bundled in the DUMB image.

---

## Silo Server

- Project: <https://github.com/Silo-Server/silo-server>
- License: GNU Affero General Public License version 3
- Upstream license:
  <https://github.com/Silo-Server/silo-server/blob/cf67b46d5d5074e56d2cd0e98d6f4ef1f009a737/LICENSE>
- Note: the optional source installer retains the selected upstream sources and
  license under the configured Silo runtime directory, normally `/opt/silo`.
  The PostgreSQL compatibility adjustment is recorded in its build provenance;
  the adjusted migration source remains alongside the compiled executable.
  Distribution package notices for libvips and pgvector remain under
  `/usr/share/doc/`.

---

## Cleanuparr

- Project: <https://github.com/Cleanuparr/Cleanuparr>
- License: GNU General Public License version 3; see the retained upstream license.
- Qualified upstream license:
  <https://github.com/Cleanuparr/Cleanuparr/blob/v2.11.3/LICENSE>
- Note: the optional managed installer retains the exact selected upstream
  sources and `LICENSE` under each instance's controller-owned runtime, normally
  `/opt/cleanuparr/<instance>/source/`. Official release assets retain their web
  assets and bundled notices. Branch and commit builds retain their immutable
  preferred-form source alongside the executable. Cleanuparr is installed only
  when selected.

---

## SABnzbd and download-processing tools

- Project: <https://github.com/sabnzbd/sabnzbd>
- License: GNU General Public License version 2 or, at your option, any later
  version.
- Upstream license:
  <https://github.com/sabnzbd/sabnzbd/blob/5.1.3/LICENSE.txt>
- Note: the optional installer retains the selected upstream source and its
  `LICENSE.txt`, `GPL2.txt` and `GPL3.txt` in the configured runtime directory,
  normally `/opt/sabnzbd`. Python dependency notices remain with their installed
  distributions in the service's isolated virtual environment.

The image and native installer use distribution packages for PAR2 repair,
UnRAR and 7-Zip. Their authoritative notices remain at
`/usr/share/doc/par2/copyright`, `/usr/share/doc/unrar/copyright` and
`/usr/share/doc/7zip/copyright`. Distribution source-package records identify
the source matching each installed package version.

UnRAR is separately licensed non-free software, not covered by SABnzbd's GPL.
Its license permits redistribution within other software packages, but prohibits
using its code to recreate the proprietary RAR compression algorithm. Preserve
the distribution's UnRAR copyright/license file; do not describe the complete
image as containing exclusively GPL-licensed software. Native Debian installs
enable the distribution's non-free component for the official `unrar` package.

---

## Apprise

- Project: <https://github.com/caronc/apprise>
- DUMB dependency range: `>=1.12.0,<2.0.0`
- License: BSD 2-Clause
- Upstream license: <https://github.com/caronc/apprise/blob/master/LICENSE>

```text
BSD 2-Clause License

Copyright (c) 2026, Chris Caron <lead2gold@gmail.com>
All rights reserved.

Redistribution and use in source and binary forms, with or without
modification, are permitted provided that the following conditions are met:

1. Redistributions of source code must retain the above copyright notice, this
   list of conditions and the following disclaimer.

2. Redistributions in binary form must reproduce the above copyright notice,
   this list of conditions and the following disclaimer in the documentation
   and/or other materials provided with the distribution.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE
FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR
SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY,
OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
```

---

## rclone

- Project: <https://github.com/rclone/rclone>
- License: MIT
- Upstream license: <https://github.com/rclone/rclone/blob/master/COPYING>
- Note: this notice was previously stored in DUMB's root `COPYING` file.

```text
Copyright (C) 2012 by Nick Craig-Wood http://www.craig-wood.com/nick/

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in
all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
THE SOFTWARE.
```

---

## EnterpriseDB system_stats

- Project: <https://github.com/EnterpriseDB/system_stats>
- License: PostgreSQL-style permissive license
- Upstream license: <https://github.com/EnterpriseDB/system_stats/blob/master/LICENSE>

```text
Copyright (c) 2019 - 2020, EnterpriseDB Corporation

Permission to use, copy, modify, and distribute this software and its
documentation for any purpose, without fee, and without a written agreement is
hereby granted, provided that the above copyright notice and this paragraph and
the following two paragraphs appear in all copies.

IN NO EVENT SHALL EnterpriseDB Corporation BE LIABLE TO ANY PARTY FOR DIRECT,
INDIRECT, SPECIAL, INCIDENTAL, OR CONSEQUENTIAL DAMAGES, INCLUDING LOST
PROFITS, ARISING OUT OF THE USE OF THIS SOFTWARE AND ITS DOCUMENTATION, EVEN IF
EnterpriseDB Corporation HAS BEEN ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.

EnterpriseDB Corporation SPECIFICALLY DISCLAIMS ANY WARRANTIES, INCLUDING, BUT
NOT LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A
PARTICULAR PURPOSE. THE SOFTWARE PROVIDED HEREUNDER IS ON AN "AS IS" BASIS, AND
EnterpriseDB Corporation HAS NO OBLIGATIONS TO PROVIDE MAINTENANCE, SUPPORT,
UPDATES, ENHANCEMENTS, OR MODIFICATIONS.
```

---

## pgAdmin 4

- Project: <https://github.com/pgadmin-org/pgadmin4>
- License: PostgreSQL License
- Upstream license: <https://github.com/pgadmin-org/pgadmin4/blob/master/LICENSE>

```text
pgAdmin 4
=========

This software is released under the PostgreSQL licence.

-------------------------------------------------------------------------------
Copyright (C) 2013 - 2026, The pgAdmin Development Team

Permission to use, copy, modify, and distribute this software and its
documentation for any purpose, without fee, and without a written agreement is
hereby granted, provided that the above copyright notice and this paragraph and
the following two paragraphs appear in all copies.

IN NO EVENT SHALL THE PGADMIN DEVELOPMENT TEAM BE LIABLE TO ANY PARTY FOR
DIRECT, INDIRECT, SPECIAL, INCIDENTAL, OR CONSEQUENTIAL DAMAGES, INCLUDING LOST
PROFITS, ARISING OUT OF THE USE OF THIS SOFTWARE AND ITS DOCUMENTATION, EVEN IF
THE PGADMIN DEVELOPMENT TEAM HAS BEEN ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.

THE PGADMIN DEVELOPMENT TEAM SPECIFICALLY DISCLAIMS ANY WARRANTIES, INCLUDING,
BUT NOT LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A
PARTICULAR PURPOSE. THE SOFTWARE PROVIDED HEREUNDER IS ON AN "AS IS" BASIS, AND
THE PGADMIN DEVELOPMENT TEAM HAS NO OBLIGATIONS TO PROVIDE MAINTENANCE, SUPPORT,
UPDATES, ENHANCEMENTS, OR MODIFICATIONS.
```

---

## Components requiring redistribution-permission review

As of July 17, 2026, the following upstream repositories used to produce or
supply files in the DUMB image did not publish a license or notice file on their
default branch:

- Zilean: <https://github.com/iPromKnight/zilean>
- Clyde (formerly cli_debrid): <https://github.com/godver3/clyde>
- zurg-testing configuration and script files:
  <https://github.com/debridmediamanager/zurg-testing>

Public source availability alone is not a redistribution license. This section
does not grant permission to use, modify, or redistribute those works. DUMB
maintainers should retain written permission from the applicable copyright
holders or request that upstream publish an appropriate license. Once a license
is published or permission terms are documented, add the applicable notice to
this file.

---

## Installation archive Zstandard compression

- Python package: <https://github.com/rogdham/backports.zstd>, pinned in the
  Poetry lockfile for Python versions before 3.14.
- License: Python Software Foundation License 2.0; package license material is
  retained in its installed .dist-info/licenses/ directory.
- The published wheels include libzstd: <https://github.com/facebook/zstd>.
  Its BSD license and bundled dependency notices remain with the wheel.
- Python 3.14 and newer use the runtime's standard compression.zstd module
  when its native extension is available. DUMB does not advertise compression
  support when the codec is absent.
