# Changelog

## [2.26.0](https://github.com/I-am-PUID-0/DUMB/compare/2.25.0...2.26.0) (2026-12-12)


### ✨ Features

* add Silo Server media service ([34bab2d](https://github.com/I-am-PUID-0/DUMB/commit/34bab2d88b18e7c7922e9ed69bf81716b6d56320)), closes [#264](https://github.com/I-am-PUID-0/DUMB/issues/264)
* **sabnzbd:** add optional manually configured local downloader ([a07a911](https://github.com/I-am-PUID-0/DUMB/commit/a07a911569630a5d67f59dd2b78403b4dd940e4f))
* **silo:** prepare scan settings with explicit user consent ([9f7bb29](https://github.com/I-am-PUID-0/DUMB/commit/9f7bb29ffee8aeb77c7fa064feff4b3d0c3e6d1c))


### 🐛 Bug Fixes

* **aiostreams:** wait for managed PostgreSQL readiness ([a0d10a1](https://github.com/I-am-PUID-0/DUMB/commit/a0d10a11ed6e7b520a718ca85f4ed2a903aa423d))
* **devcontainer:** isolate Git verification hooks ([7fc0a62](https://github.com/I-am-PUID-0/DUMB/commit/7fc0a62ab447ca78f67b50019f4e8968cd61c8d3))
* harden private state folders and correct onboarding permissions ([68dab37](https://github.com/I-am-PUID-0/DUMB/commit/68dab37c9e59eec8806990e23de5c65fcfa7d126))
* **infinidysk:** settle acknowledged migration recovery ([e9e7c45](https://github.com/I-am-PUID-0/DUMB/commit/e9e7c45e23e9a2a22e643b27dfcdce1c0bf7189c)), closes [#424](https://github.com/I-am-PUID-0/DUMB/issues/424)
* **migration:** normalize Seerr invalid media-added dates ([ce2f5d3](https://github.com/I-am-PUID-0/DUMB/commit/ce2f5d37ce9a7eabbfdc390c67221e40215d22e9))
* preserve imported IDs in PostgreSQL identity columns ([a54aa5a](https://github.com/I-am-PUID-0/DUMB/commit/a54aa5a628d5100d7406e208aeca2abe57acb2b8))
* **setup:** clarify Silo actions and browse library folders ([994b5ad](https://github.com/I-am-PUID-0/DUMB/commit/994b5ad639a7e7492fab98535e0a44bd11c029a9))
* **silo:** automatically repair managed receipt ownership ([47ea57a](https://github.com/I-am-PUID-0/DUMB/commit/47ea57a98bf004dd6a73098b857a8ddfdfc440da))
* **silo:** prepare private state under inherited storage ACLs ([9d481a2](https://github.com/I-am-PUID-0/DUMB/commit/9d481a27ce91658f5bed8f2e3410d18efb7a27f3))
* **silo:** preserve PostgreSQL ports and budget frontend builds ([2235d97](https://github.com/I-am-PUID-0/DUMB/commit/2235d976ffd4cf7ae4b9238243a3daceb681045a))
* **silo:** preserve recovery ownership across restarts ([94ece39](https://github.com/I-am-PUID-0/DUMB/commit/94ece39a29825224ed212ac45f2449d92b4a3cc4))
* unblock guarded Silo onboarding and retain setup failures ([41ac398](https://github.com/I-am-PUID-0/DUMB/commit/41ac39865d04309860df05d3568b96d4de532a09)), closes [#264](https://github.com/I-am-PUID-0/DUMB/issues/264)


### 🤡 Other Changes

* **dev:** track next release 2.25.1 ([8bfba0d](https://github.com/I-am-PUID-0/DUMB/commit/8bfba0d1095a78cde956dbae926f0f7dd6bb69ce))
* **dev:** track next release 2.26.0 ([879f558](https://github.com/I-am-PUID-0/DUMB/commit/879f558d9603da78157ee794965d3e530af1c5d3))


### 🛠️ Build System

* **deps:** bump apprise from 2.2.0 to 2.3.0 ([#404](https://github.com/I-am-PUID-0/DUMB/issues/404)) ([6cf2afd](https://github.com/I-am-PUID-0/DUMB/commit/6cf2afde6169661b89b12c842706ed6497cb2fcf))
* **deps:** refresh backend dependencies and preserve locked crypto ([#429](https://github.com/I-am-PUID-0/DUMB/issues/429)) ([1e97111](https://github.com/I-am-PUID-0/DUMB/commit/1e97111bc7a52916c6a9680368abf7737fc7cad7))
* **deps:** refresh dependencies and resolve audit blockers ([#417](https://github.com/I-am-PUID-0/DUMB/issues/417)) ([734f890](https://github.com/I-am-PUID-0/DUMB/commit/734f890abde3c63dad08bb071e1f8c4e8f81e7b6))
* **deps:** update zstd, packaging and uvicorn ([#409](https://github.com/I-am-PUID-0/DUMB/issues/409)) ([ae56a90](https://github.com/I-am-PUID-0/DUMB/commit/ae56a90067a783b26b106321273a5c4c2db7b9f3))

## [2.25.0](https://github.com/I-am-PUID-0/DUMB/compare/2.24.0...2.25.0) (2026-12-01)


### ✨ Features

* **infinidysk:** apply native FUSE tuning inside DUMB ([f6d051d](https://github.com/I-am-PUID-0/DUMB/commit/f6d051d7a1e297a44b5bdfa83f148b96ea817c29))


### 🐛 Bug Fixes

* keep backup checks responsive and revalidate cleanup aliases ([78eb7ff](https://github.com/I-am-PUID-0/DUMB/commit/78eb7ff1efc76d4423a1f9959a505100364d9894))
* tolerate busy network namespaces during FUSE tuning ([483fd55](https://github.com/I-am-PUID-0/DUMB/commit/483fd5557cee36662168e355a58f631a5d107f99))


### 🤡 Other Changes

* **dev:** track next release 2.25.0 ([c5e369c](https://github.com/I-am-PUID-0/DUMB/commit/c5e369ca3f513293f04dacf2f06ea1a41a52b6cf))

## [2.24.0](https://github.com/I-am-PUID-0/DUMB/compare/2.23.0...2.24.0) (2026-11-30)


### ✨ Features

* **api:** expose backup destination management ([0bcc6c3](https://github.com/I-am-PUID-0/DUMB/commit/0bcc6c3e3d16ad0b450ab8bb0189e52181e8b020))
* **audiobookshelf:** add managed service lifecycle and onboarding ([f984296](https://github.com/I-am-PUID-0/DUMB/commit/f9842968c29dcbe3999e5af97e7546c047f6efa5))
* back up and restore selected service instances ([65ccf3f](https://github.com/I-am-PUID-0/DUMB/commit/65ccf3f52dc65e262f768c99089cc57a89b02d7f))
* **backups:** add direct admission and reuse the cold inventory ([1521207](https://github.com/I-am-PUID-0/DUMB/commit/152120762a697ea9a627a310e1d4481e7c9189c7))
* **backups:** add safe cancellation and preserve verified archives ([e6346ae](https://github.com/I-am-PUID-0/DUMB/commit/e6346ae32105ac26dcdf9a5837d7b83b3ff64d13))
* **backups:** add verified archives and restore transactions ([d7e9231](https://github.com/I-am-PUID-0/DUMB/commit/d7e92315344240f4bce3c4e8232a177e1f6e83b8))
* **backups:** allow trusted shared archive permissions ([7bb2349](https://github.com/I-am-PUID-0/DUMB/commit/7bb2349582894358547fcf15f5d16f1d192851f1))
* **backups:** coordinate installation backups and recovery ([be8df42](https://github.com/I-am-PUID-0/DUMB/commit/be8df4280e4b1de9ef328f1783e483ee7b71f567))
* **backups:** register verified container storage destinations ([bca75ae](https://github.com/I-am-PUID-0/DUMB/commit/bca75aebd18cbb7b8d0c542a0ce9162a28f7e76a))
* **backups:** restore explicitly trusted shared archive files ([91a0c34](https://github.com/I-am-PUID-0/DUMB/commit/91a0c341c9eebfd1f4b9c95074d319ee6b6e3d51))
* **backups:** restore verified InfiniDysk archive trees ([2e84277](https://github.com/I-am-PUID-0/DUMB/commit/2e84277ac6df5d554133dc63490e87111e75346b))
* **backups:** stream optional Zstandard installation archives ([2c469c3](https://github.com/I-am-PUID-0/DUMB/commit/2c469c3cda899dbda825c257d3366fdb7e861630))
* **backups:** track preview and archive progress ([09e81e8](https://github.com/I-am-PUID-0/DUMB/commit/09e81e8564b6dbafd79010e3804b2e4407bcfdc6))
* **build:** select the frontend source for development images ([36dfe5f](https://github.com/I-am-PUID-0/DUMB/commit/36dfe5fc46381284ad196555456d053b93ff3b26))
* **clyde:** support upstream rename and existing-install upgrades ([3710f3a](https://github.com/I-am-PUID-0/DUMB/commit/3710f3a122d6fb84e37a2b01a4449e3f4b092a86))
* **frontend:** report validated image source identity ([6af193c](https://github.com/I-am-PUID-0/DUMB/commit/6af193c9ebf606a895d3163120d452180582449c))
* **image:** bundle Intel OpenCL runtimes on amd64 ([c1627e6](https://github.com/I-am-PUID-0/DUMB/commit/c1627e6e80dd1c5010f26d779eaaaf63ba782eac))
* **infinidysk:** add native v2 runtime and guided migration ([4aa8e91](https://github.com/I-am-PUID-0/DUMB/commit/4aa8e918acbcfd3eca046af606ced8aacb43b94a))
* **infinidysk:** allow migration without queued downloads ([1ff799d](https://github.com/I-am-PUID-0/DUMB/commit/1ff799d67e24e96b47369d995d323e65baf29d55))
* **infinidysk:** expose low-space migration and reviewed skips ([29fa3c7](https://github.com/I-am-PUID-0/DUMB/commit/29fa3c7ff64302f9048032e1bec385e3a6473e67))
* **infinidysk:** expose migration stages and storage work ([8069338](https://github.com/I-am-PUID-0/DUMB/commit/8069338b93c10a7816e93c04bb8443e40f9b851d))
* **infinidysk:** expose migration storage estimates ([843f30e](https://github.com/I-am-PUID-0/DUMB/commit/843f30ebfdb4b58d1697f85180e5f4a3600ffb58))
* **infinidysk:** make migration previews resumable ([0fdd1cd](https://github.com/I-am-PUID-0/DUMB/commit/0fdd1cdaad6b8bd12f556079d595bfe50cc8ab5f))
* **infinidysk:** offload legacy blobs during v2 migration ([7ee7d8b](https://github.com/I-am-PUID-0/DUMB/commit/7ee7d8b1c3d2a3dfcf85fa8352f8bdbcee075249))
* **infinidysk:** prepare once and activate the reviewed migration ([2a05450](https://github.com/I-am-PUID-0/DUMB/commit/2a0545052c1fffce6fd50d5fa1308727de4055f6))
* **infinidysk:** reconcile native import reports ([e768163](https://github.com/I-am-PUID-0/DUMB/commit/e7681638f9ef9615494a295f55ef7cf3d33e174b))
* **infinidysk:** recover archive-backed local storage reuse ([6878bf6](https://github.com/I-am-PUID-0/DUMB/commit/6878bf69e4f63ffc9fdd8807b760d932810a0b53))
* **infinidysk:** report archive recovery progress ([45e94b7](https://github.com/I-am-PUID-0/DUMB/commit/45e94b775a6629e0ee5961726c44107a8e75c6fa))
* **infinidysk:** retain migration archives on selected storage ([0de5c99](https://github.com/I-am-PUID-0/DUMB/commit/0de5c992cfa843b6b58f3c7fabccb314365f6915))
* **infinidysk:** retire validated v1 installations ([8ef9378](https://github.com/I-am-PUID-0/DUMB/commit/8ef9378628f3e465df6ba002069ba8bf6301b959))
* **infinidysk:** support native v2 embedding and runtime updates ([075fd80](https://github.com/I-am-PUID-0/DUMB/commit/075fd80ef351461337278e870ee75856e2ab2832))
* **migrations:** add cancellable process supervision ([c3b55fd](https://github.com/I-am-PUID-0/DUMB/commit/c3b55fd7c87c366a50972856eb717b188b13171f))
* **setup:** add post-start guidance and preserve deferrals ([09a3f54](https://github.com/I-am-PUID-0/DUMB/commit/09a3f54e31742c025dc05811edeae21fad437773))
* **setup:** add retained automation and guarded native onboarding ([efc2dcb](https://github.com/I-am-PUID-0/DUMB/commit/efc2dcb5c802b270ffe1f526d2a22747fd5a63c2))
* **symlinks:** use registered storage for backup and restore ([4f5a3cf](https://github.com/I-am-PUID-0/DUMB/commit/4f5a3cf639be6c555e29ad5d6c9586e885680bab))
* **versioning:** synchronize dev metadata and stamp immutable builds ([f7bac2b](https://github.com/I-am-PUID-0/DUMB/commit/f7bac2bf0997c63aa5e6b4c5c0afb3c5ea821403))
* **whisparr:** preserve separate libraries when switching versions ([3cdd9b6](https://github.com/I-am-PUID-0/DUMB/commit/3cdd9b6369b7fde578615b47c0620afbf44157cd)), closes [#359](https://github.com/I-am-PUID-0/DUMB/issues/359)


### 🐛 Bug Fixes

* **backups:** accept cancelled jobs in destination usage checks ([64258ea](https://github.com/I-am-PUID-0/DUMB/commit/64258eab0aff3a0bd8d30f0a1526386f57326e26))
* **backups:** accept literal file and symlink inventory roots ([bb9f31e](https://github.com/I-am-PUID-0/DUMB/commit/bb9f31ea1e6591d74d15b1271448582dc4566bf9))
* **backups:** admit complete archives using available capacity ([25da5c0](https://github.com/I-am-PUID-0/DUMB/commit/25da5c043cec870a9b9683696a158913c170a8e8))
* **backups:** include pgAgent in the managed lifecycle ([6a3c763](https://github.com/I-am-PUID-0/DUMB/commit/6a3c7638d328f5f0f2f016aceb815889f089f648))
* **backups:** isolate managed manifest reads from legacy paths ([6a71157](https://github.com/I-am-PUID-0/DUMB/commit/6a711577fd7f2b3b77b30e60ff874aa7c5b96d86))
* **backups:** normalize inherited SGID on private controller state ([a83e5b8](https://github.com/I-am-PUID-0/DUMB/commit/a83e5b8c21deccc45453271345191e2f82b032f5))
* **backups:** preserve cold snapshots and actionable recovery ([d1d6116](https://github.com/I-am-PUID-0/DUMB/commit/d1d6116bcbd195599bd27fc6c1b4e5db878e2842))
* **backups:** preserve storage ownership and guard destination changes ([e029d9e](https://github.com/I-am-PUID-0/DUMB/commit/e029d9eb20fe9902edf1368410273b2ff84734e5))
* **backups:** recover retained services in dependency order ([75e7259](https://github.com/I-am-PUID-0/DUMB/commit/75e725911b4b3688902bf34615a8b6fa6a00f3a3))
* **build:** prevent native codec installation races ([7762cf9](https://github.com/I-am-PUID-0/DUMB/commit/7762cf9e54610f104ca4a536a922525e7d79d0a1))
* **build:** publish selected frontends on the normal dev tag ([99f6541](https://github.com/I-am-PUID-0/DUMB/commit/99f6541150d67c0c1a9faa5af5223480f2ca20bd))
* **config:** parse PostgreSQL settings without regex backtracking ([13bf3c2](https://github.com/I-am-PUID-0/DUMB/commit/13bf3c2fc27f74288f4e301f16a7c3c5b7b9adfc))
* **deps:** update OpenTelemetry API security patch ([ee8434d](https://github.com/I-am-PUID-0/DUMB/commit/ee8434d32de80d0454ecd7e83507a0e51b584e71))
* **deps:** update vulnerable Python dependencies ([470e8ad](https://github.com/I-am-PUID-0/DUMB/commit/470e8ad01994ea01c37a25f5e684ed3c72d08cfa))
* **infinidysk:** add durable cancellation and recoverable migration status ([c8e067e](https://github.com/I-am-PUID-0/DUMB/commit/c8e067e45205879081549642e23103ad1b7a7993)), closes [#387](https://github.com/I-am-PUID-0/DUMB/issues/387)
* **infinidysk:** allow healthy migrations to finish on slow storage ([a422955](https://github.com/I-am-PUID-0/DUMB/commit/a42295506cdbf99178b265899bfe77bb0c8e6b67))
* **infinidysk:** bound migration scan progress writes ([9840915](https://github.com/I-am-PUID-0/DUMB/commit/9840915f2df6dfdd8ce868e712f5a6e73ab456b0))
* **infinidysk:** correct PostgreSQL snapshot addresses ([5d74879](https://github.com/I-am-PUID-0/DUMB/commit/5d74879c5ccd36ef23d84abecb6078c1a2c7d0a5))
* **infinidysk:** forward verified census during import validation ([90778cb](https://github.com/I-am-PUID-0/DUMB/commit/90778cb260ae2d08c4aba7a064944a753607b67c))
* **infinidysk:** guard cleanup against database URI references ([38e1873](https://github.com/I-am-PUID-0/DUMB/commit/38e1873b7eff2866f0080b47ad4ce0ed3e622e3c))
* **infinidysk:** keep installs and automatic updates on infinidysk 1.x ([#378](https://github.com/I-am-PUID-0/DUMB/issues/378)) ([857143b](https://github.com/I-am-PUID-0/DUMB/commit/857143bf8773b1d3624d9d1815a0c5f6f6f5a856))
* **infinidysk:** keep migration admission and status responsive ([7e3ad03](https://github.com/I-am-PUID-0/DUMB/commit/7e3ad035e3f27600859ea33554c2a8b14b9e3a8c))
* **infinidysk:** permit bounded provider reads during isolated import ([8700f3d](https://github.com/I-am-PUID-0/DUMB/commit/8700f3d59c7e129589cdede13726ee1b3b7248a1)), closes [#387](https://github.com/I-am-PUID-0/DUMB/issues/387)
* **infinidysk:** preserve accepted v2 state during migration recovery ([7e46680](https://github.com/I-am-PUID-0/DUMB/commit/7e46680ccc1c6f66acd7bd0692dff7e9922730b8))
* **infinidysk:** preserve pooled provider sessions during migration ([9e2b6c6](https://github.com/I-am-PUID-0/DUMB/commit/9e2b6c6e0bc46922e4582470eda62d7bcf24d372))
* **infinidysk:** preserve source locale during backup verification ([8fea381](https://github.com/I-am-PUID-0/DUMB/commit/8fea381d3f45d7c7a82e974cf24e2de81c18b998))
* **infinidysk:** preserve valid state during v2 updates ([99ed15b](https://github.com/I-am-PUID-0/DUMB/commit/99ed15b27a70f726743f41326def8108092d3568))
* **infinidysk:** publish native database conversion progress ([b470b70](https://github.com/I-am-PUID-0/DUMB/commit/b470b70bd2e68389f664aa899f4e9f387b47d355))
* **infinidysk:** recognize encoded empty Arr test responses ([0e2803f](https://github.com/I-am-PUID-0/DUMB/commit/0e2803ffa8ef44ad36c851d3de455470976440f3))
* **infinidysk:** record staged files after CIFS write close ([ad75388](https://github.com/I-am-PUID-0/DUMB/commit/ad753887fe61f258e60a4881699a8d430cef4962))
* **infinidysk:** recover stale mounts and support beta.12 settings ([5dfe033](https://github.com/I-am-PUID-0/DUMB/commit/5dfe033652340fe8dc5957ad9807ba34e2ef4e78))
* **infinidysk:** repair v2 setup, embedding, and Arr credentials ([7660ea0](https://github.com/I-am-PUID-0/DUMB/commit/7660ea042e1d5b39e4832db65b27e0f1b6ac433d))
* **infinidysk:** require authentication for compatibility forwarding ([1590070](https://github.com/I-am-PUID-0/DUMB/commit/15900705fb6fe8be8a50285d5bbb7d77913b39fc))
* **infinidysk:** restore startup for unrecorded v2 installs ([0350345](https://github.com/I-am-PUID-0/DUMB/commit/03503456bf16584af0ec01d525d5ad639a7300d4))
* **infinidysk:** retain provider diagnostics through migration recovery ([bbcfd8a](https://github.com/I-am-PUID-0/DUMB/commit/bbcfd8a57e357eec1dfeda95699de06f6dfd30a4))
* **infinidysk:** review omissions and retry paused DUMB stages ([2466a4f](https://github.com/I-am-PUID-0/DUMB/commit/2466a4ffece10ec0c828fb7a40b261d4ca4597fe))
* **infinidysk:** separate migration admission from background writes ([0d99d98](https://github.com/I-am-PUID-0/DUMB/commit/0d99d9870c613978e0180c24d6c46ae4e63fc88d))
* **infinidysk:** separate v2 startup from migration recovery ([3914424](https://github.com/I-am-PUID-0/DUMB/commit/3914424eebce48b9eb97bd841eff1b46f8c680f1))
* **infinidysk:** stabilize online SQLite recovery snapshots ([eb6d4ce](https://github.com/I-am-PUID-0/DUMB/commit/eb6d4ced906b603eada33b0c47754e29dae10298))
* **infinidysk:** start PostgreSQL installs after SQLite cleanup ([b9292c2](https://github.com/I-am-PUID-0/DUMB/commit/b9292c28b093910f0f699cb2871f4d8c28690199))
* **infinidysk:** stream complete migration source inventories ([0461dfd](https://github.com/I-am-PUID-0/DUMB/commit/0461dfd5393d733ebcd331921e739318b1121070))
* **infinidysk:** use standard release version controls ([80fd481](https://github.com/I-am-PUID-0/DUMB/commit/80fd4818f9b9d042d634d6d23077b66c03edbc5f))
* **infinidysk:** validate installed revisions and finish rollback cleanup ([e321a8b](https://github.com/I-am-PUID-0/DUMB/commit/e321a8bd3b8732be292d5c67117dae54ae37110e))
* **infinidysk:** verify CIFS staging and report migration I/O ([db2378e](https://github.com/I-am-PUID-0/DUMB/commit/db2378e3387cbd8efc997f7eb12c9e5e93892988))
* **infinidysk:** verify migration prerequisites and target access ([1b34ad7](https://github.com/I-am-PUID-0/DUMB/commit/1b34ad739a9f7bc5c3aa05e15823a0d663d0af3f))
* **lifecycle:** preserve configured startup during recovery ([3b4577f](https://github.com/I-am-PUID-0/DUMB/commit/3b4577fe7a1ea777a06a9403cedf758b04a2e3d0))
* **logs:** preserve InfiniDysk v2 tracing metadata ([a177ed0](https://github.com/I-am-PUID-0/DUMB/commit/a177ed07eb08f4a5beff30bfc8b46212231004ce))
* **metrics:** close history connections and guard backup persistence ([08cd148](https://github.com/I-am-PUID-0/DUMB/commit/08cd148b2247e5a58240e46147ceb6813a60b313))
* **pgadmin:** build missing web assets from signed matching source ([56999de](https://github.com/I-am-PUID-0/DUMB/commit/56999dec500ac907c8159115288f16cf39ba1ecf))
* **pgadmin:** resolve managed web entrypoint on every launch ([2f54279](https://github.com/I-am-PUID-0/DUMB/commit/2f5427990b55b21ceaf21db892fc2e8b17240f52))
* **postgres:** keep pgAdmin registration failures nonfatal ([757a26f](https://github.com/I-am-PUID-0/DUMB/commit/757a26f2f61684393f21da018c85b8022adf335c))
* preserve migration history during native validation ([7088ef4](https://github.com/I-am-PUID-0/DUMB/commit/7088ef4a15d0b775451445a805596c304a49b69b))
* restore CLI Debrid startup and scheduler progress ([9dca917](https://github.com/I-am-PUID-0/DUMB/commit/9dca917440c46d94908c6aa96d45aa5d37491f04))
* **security:** harden ownership records and transport checks ([75a962e](https://github.com/I-am-PUID-0/DUMB/commit/75a962ebf6c55e1d2a6329152948f4805433ba14))
* **security:** make the NNTP TLS floor explicit on every path ([3639205](https://github.com/I-am-PUID-0/DUMB/commit/3639205aaaadbacab95ef4bec763ec512ea751ba))
* **security:** make the NNTP TLS minimum explicit ([2b29200](https://github.com/I-am-PUID-0/DUMB/commit/2b29200453903a4442c6e15d92282061c8031891)), closes [#387](https://github.com/I-am-PUID-0/DUMB/issues/387)
* **setup:** distinguish unavailable state from missing saved runs ([d392449](https://github.com/I-am-PUID-0/DUMB/commit/d392449ee199160ce9443e79b8644485390210e7))
* **startup:** preserve pending InfiniDysk migration recovery ([e273d05](https://github.com/I-am-PUID-0/DUMB/commit/e273d05acd87b430d8764f542c00e739252a2665))
* **state:** preserve private controller ownership at startup ([d757cd2](https://github.com/I-am-PUID-0/DUMB/commit/d757cd2b9dc4f2e969424daa886c008aa93f0825))
* **updates:** suppress older stable frontend notices ([7f66c94](https://github.com/I-am-PUID-0/DUMB/commit/7f66c94fd21836e7c6b9403276f2b1d375608366))
* **versioning:** separate the released baseline from dev candidates ([4338d4b](https://github.com/I-am-PUID-0/DUMB/commit/4338d4ba4be5057a50dd8fe1339d52ed95147e55))


### ⚡ Performance Improvements

* **infinidysk:** avoid duplicate archive and blob reads ([5763d8e](https://github.com/I-am-PUID-0/DUMB/commit/5763d8e2c640e5a261aaadc041c738c673fc96ef))


### 📖 Documentation

* prefer GHCR container image references ([b138f91](https://github.com/I-am-PUID-0/DUMB/commit/b138f911dadb0dca505aff1e13103fc5f8af67d4))
* showcase the DUMB frontend in the README ([5d1ea00](https://github.com/I-am-PUID-0/DUMB/commit/5d1ea009791705d34c261c28c9fe7a7b15d61061))


### 🚀 CI/CD Pipeline

* install FFmpeg for real workflow decoder tests ([f7c2731](https://github.com/I-am-PUID-0/DUMB/commit/f7c2731989097db66fb3020feada5fd2b6c78c32))


### 🛠️ Build System

* **deps-dev:** bump pre-commit from 4.6.2 to 4.7.0 ([#364](https://github.com/I-am-PUID-0/DUMB/issues/364)) ([9160f9d](https://github.com/I-am-PUID-0/DUMB/commit/9160f9d17f311b0c3131e4e445e9e1fc7cbed86b))
* **deps-dev:** bump ruff from 0.17.0 to 0.17.4 ([#366](https://github.com/I-am-PUID-0/DUMB/issues/366)) ([f989bb9](https://github.com/I-am-PUID-0/DUMB/commit/f989bb92d8fa567ca417de2cc9b72022092668c2))
* **deps-dev:** bump ruff from 0.17.4 to 0.17.5 ([#391](https://github.com/I-am-PUID-0/DUMB/issues/391)) ([ec0bd6a](https://github.com/I-am-PUID-0/DUMB/commit/ec0bd6a9cf185d2880cb6df0218b51204b0935da))
* **deps-dev:** bump ruff from 0.17.5 to 0.17.6 ([#399](https://github.com/I-am-PUID-0/DUMB/issues/399)) ([c99ebdb](https://github.com/I-am-PUID-0/DUMB/commit/c99ebdb7583c8436cc6fc9fbafec5f9b0441593c))
* **deps:** bump actions/setup-python from 7.0.0 to 7.1.0 ([#376](https://github.com/I-am-PUID-0/DUMB/issues/376)) ([2cb2f23](https://github.com/I-am-PUID-0/DUMB/commit/2cb2f23fed8a12fb792d236f5eb70700cf396dd9))
* **deps:** bump apprise from 2.0.1 to 2.1.0 ([#384](https://github.com/I-am-PUID-0/DUMB/issues/384)) ([e9d3c87](https://github.com/I-am-PUID-0/DUMB/commit/e9d3c879f26ef596017f27f2da575c230b2e47a6))
* **deps:** bump apprise from 2.1.0 to 2.2.0 ([#385](https://github.com/I-am-PUID-0/DUMB/issues/385)) ([f4dd3ec](https://github.com/I-am-PUID-0/DUMB/commit/f4dd3ec157bce1edc84e2d0743a9f79fa218dffc))
* **deps:** bump docker/login-action from 4.6.0 to 4.8.0 ([#381](https://github.com/I-am-PUID-0/DUMB/issues/381)) ([9cd51e8](https://github.com/I-am-PUID-0/DUMB/commit/9cd51e81324cfbe158d9406961d5f7bf0a1177b6))
* **deps:** bump fastapi from 0.143.0 to 0.162.0 ([#372](https://github.com/I-am-PUID-0/DUMB/issues/372)) ([5f3925e](https://github.com/I-am-PUID-0/DUMB/commit/5f3925e7945c9dc382cd31fc007ad2870abc6ec1))
* **deps:** bump fastapi from 0.162.0 to 0.162.2 ([#386](https://github.com/I-am-PUID-0/DUMB/issues/386)) ([36a4d6c](https://github.com/I-am-PUID-0/DUMB/commit/36a4d6cbbd85e0f6be6bf46617b918d09425cb18))
* **deps:** bump fastapi from 0.162.2 to 0.162.5 ([#392](https://github.com/I-am-PUID-0/DUMB/issues/392)) ([716c224](https://github.com/I-am-PUID-0/DUMB/commit/716c2248d80359320793e736a67177d816a2b081))
* **deps:** bump fastapi from 0.162.5 to 0.162.7 ([#393](https://github.com/I-am-PUID-0/DUMB/issues/393)) ([61e71ae](https://github.com/I-am-PUID-0/DUMB/commit/61e71ae1ab37d9798c45aac82954578a0fe281df))
* **deps:** bump fastapi from 0.162.7 to 0.163.1 ([#394](https://github.com/I-am-PUID-0/DUMB/issues/394)) ([2b97d51](https://github.com/I-am-PUID-0/DUMB/commit/2b97d51e97a471809d0007df22f818bac6a19f24))
* **deps:** bump fastapi from 0.163.1 to 0.165.0 ([#400](https://github.com/I-am-PUID-0/DUMB/issues/400)) ([a4368a6](https://github.com/I-am-PUID-0/DUMB/commit/a4368a6ee65957a6ab64d27e176eec5facfa5169))
* **deps:** bump passlib from 1.7.4 to 1.9.5 ([#406](https://github.com/I-am-PUID-0/DUMB/issues/406)) ([4694795](https://github.com/I-am-PUID-0/DUMB/commit/46947951384fcadf8c2f5f6cc82cf20086cc1829))
* **deps:** bump pydantic from 2.14.1 to 2.14.3 ([#383](https://github.com/I-am-PUID-0/DUMB/issues/383)) ([6d0ddcf](https://github.com/I-am-PUID-0/DUMB/commit/6d0ddcf2cc88589db0781291d0ad67f828b49564))
* **deps:** bump pydantic from 2.14.3 to 2.14.4 ([#402](https://github.com/I-am-PUID-0/DUMB/issues/402)) ([355eec3](https://github.com/I-am-PUID-0/DUMB/commit/355eec3727a5c1083639f430f71bcefa79d2df87))
* **deps:** bump pyyaml from 6.0.3 to 6.0.4 ([#403](https://github.com/I-am-PUID-0/DUMB/issues/403)) ([19bfbae](https://github.com/I-am-PUID-0/DUMB/commit/19bfbaedf5928c357a887bae596d9d2cb556337b))
* **deps:** bump regex from 2026.11.15 to 2026.11.19 ([#401](https://github.com/I-am-PUID-0/DUMB/issues/401)) ([61e0e18](https://github.com/I-am-PUID-0/DUMB/commit/61e0e1816e59fa179678ab5b92a006874904e961))
* **deps:** bump regex from 2026.11.19 to 2026.11.25 ([#407](https://github.com/I-am-PUID-0/DUMB/issues/407)) ([0140547](https://github.com/I-am-PUID-0/DUMB/commit/0140547420b743c9934b604700c2eda9d9bef009))
* **deps:** bump regex from 2026.11.9 to 2026.11.15 ([83cd39d](https://github.com/I-am-PUID-0/DUMB/commit/83cd39d64935d214ca4bc32f8d9d957b54619f8d))
* **deps:** bump regex from 2026.9.29 to 2026.11.9 ([#388](https://github.com/I-am-PUID-0/DUMB/issues/388)) ([db2133a](https://github.com/I-am-PUID-0/DUMB/commit/db2133aadfec5486acb3748fccebeba9ee3923ed))
* **deps:** bump scalar-fastapi from 1.10.0 to 1.10.1 ([#398](https://github.com/I-am-PUID-0/DUMB/issues/398)) ([7cc3a80](https://github.com/I-am-PUID-0/DUMB/commit/7cc3a80844b3ba2003709fdf0b94cc8a23ec4089))
* **deps:** bump scalar-fastapi from 1.10.1 to 1.12.0 ([#405](https://github.com/I-am-PUID-0/DUMB/issues/405)) ([e9da318](https://github.com/I-am-PUID-0/DUMB/commit/e9da3180b92ee21bb766b810e08b8813e0967460))
* **deps:** bump scalar-fastapi from 1.9.1 to 1.9.3 ([#390](https://github.com/I-am-PUID-0/DUMB/issues/390)) ([553af45](https://github.com/I-am-PUID-0/DUMB/commit/553af454048ae4b11d2b9532214d3eaf31e4fa89))
* **deps:** bump scalar-fastapi from 1.9.3 to 1.10.0 ([90d2540](https://github.com/I-am-PUID-0/DUMB/commit/90d2540a8a96f6257bbd643a5b0cd6a8276a345b))
* **deps:** bump starlette from 1.7.0 to 1.10.0 ([#369](https://github.com/I-am-PUID-0/DUMB/issues/369)) ([fba376a](https://github.com/I-am-PUID-0/DUMB/commit/fba376aa08a0ae1752dd36c283aa3e0a272c6b5b))
* **deps:** bump websockets from 17.2 to 17.4 ([#371](https://github.com/I-am-PUID-0/DUMB/issues/371)) ([38befc3](https://github.com/I-am-PUID-0/DUMB/commit/38befc311cc9a0bf637b1aaedb224c53c0124dbc))
* **deps:** merge reviewed regex update ([#396](https://github.com/I-am-PUID-0/DUMB/issues/396)) ([5c9c365](https://github.com/I-am-PUID-0/DUMB/commit/5c9c365acb57432281698061ad357ef82327a383))
* **deps:** merge reviewed Scalar update ([#397](https://github.com/I-am-PUID-0/DUMB/issues/397)) ([9edff88](https://github.com/I-am-PUID-0/DUMB/commit/9edff8830b608ebc1a83142bf98731f1af0d740b))

## [2.23.0](https://github.com/I-am-PUID-0/DUMB/compare/2.22.1...2.23.0) (2026-10-13)


### ✨ Features

* **whisparr:** add v2 and Eros selection with database safeguards ([b24a2c1](https://github.com/I-am-PUID-0/DUMB/commit/b24a2c1202184569cfc257965fa07697b2b17688)), closes [#359](https://github.com/I-am-PUID-0/DUMB/issues/359)


### 🐛 Bug Fixes

* **decypharr:** add TorBox defaults and preserve bootstrap mounts ([7b5b642](https://github.com/I-am-PUID-0/DUMB/commit/7b5b642442aa3016d35e1cc40e767cc4c2f87dff))
* **deps:** refresh dependencies and repair source-build compatibility ([f9f41da](https://github.com/I-am-PUID-0/DUMB/commit/f9f41da8469fed209a18c9c673230516fbd6bbcd))
* **download:** preserve archive rollback on mounted service roots ([6636b73](https://github.com/I-am-PUID-0/DUMB/commit/6636b73c7bfe312b68a7f256c81b06b7a64c4eb9)), closes [#335](https://github.com/I-am-PUID-0/DUMB/issues/335)
* **health:** recognize Emby's native ping identity as healthy ([da7b15d](https://github.com/I-am-PUID-0/DUMB/commit/da7b15d92a9c1bd318d5d807951357d385afbb47))
* **infinidysk:** persist stable keys and recover rejected credentials ([57db0a1](https://github.com/I-am-PUID-0/DUMB/commit/57db0a160db989a639ba7e14af97511f8cd302b4))
* **migration:** bind imports to validated PostgreSQL public tables ([ea59d1d](https://github.com/I-am-PUID-0/DUMB/commit/ea59d1d7eb4b456d4c05da58e11d42b61c4e248c))
* **runtime:** reap orphaned children with container init ([984111d](https://github.com/I-am-PUID-0/DUMB/commit/984111d3e9c4b6944de8df4401e803c70788f0e5)), closes [#344](https://github.com/I-am-PUID-0/DUMB/issues/344)
* **security:** verify bootstrap signatures and release digests ([2a10f2e](https://github.com/I-am-PUID-0/DUMB/commit/2a10f2e9356d34c614de266c6f0a932fca8ce638))
* **zurg:** edit root YAML settings without corrupting providers ([007f1f3](https://github.com/I-am-PUID-0/DUMB/commit/007f1f3a0e87a83b3b1597cd0733a728eac8b7b0)), closes [#346](https://github.com/I-am-PUID-0/DUMB/issues/346)


### 🛠️ Build System

* **deps:** bump actions/upload-artifact from 7.0.1 to 7.0.2 ([#360](https://github.com/I-am-PUID-0/DUMB/issues/360)) ([0f36446](https://github.com/I-am-PUID-0/DUMB/commit/0f3644612f1ecc16f3cff7d4a9288083ea1d2644))
* **deps:** bump apprise from 1.13.1 to 2.0.1 ([#361](https://github.com/I-am-PUID-0/DUMB/issues/361)) ([9a627df](https://github.com/I-am-PUID-0/DUMB/commit/9a627df9cb4b5a775edcaea66c12d18ec5cfab59))
* require Node &gt;=24.15.0 &lt;25 in DUMB images ([50e0382](https://github.com/I-am-PUID-0/DUMB/commit/50e03820deef48374337784de3f1e2e6f548819f))

## [2.22.1](https://github.com/I-am-PUID-0/DUMB/compare/2.22.0...2.22.1) (2026-09-10)


### 🐛 Bug Fixes

* **jellyfin:** preserve ffmpeg selection and supplementary GPU groups ([79637cb](https://github.com/I-am-PUID-0/DUMB/commit/79637cb3cd67188d75af96772501b8c2b6596a29)), closes [#342](https://github.com/I-am-PUID-0/DUMB/issues/342)
* suppress inactive-service notices and retire harmless protection incidents ([3758ec1](https://github.com/I-am-PUID-0/DUMB/commit/3758ec16ef001f6b4c46e61d3041d51fd9694607))
* **tautulli:** refresh bundled templates while preserving runtime data ([e243996](https://github.com/I-am-PUID-0/DUMB/commit/e243996c4d942d882b55acc917938f8095586c38))
* **updates:** honor explicit release installs across shared service setup ([301fa81](https://github.com/I-am-PUID-0/DUMB/commit/301fa81d511dee90c592c819fe6aaffcf701d146))


### 🛠️ Build System

* **deps:** update Ruff and workflow-dispatch ([6a2bcb5](https://github.com/I-am-PUID-0/DUMB/commit/6a2bcb5e0a1a3070dae9d9c5c9d9ac5d9eeb5da4))

## [2.22.0](https://github.com/I-am-PUID-0/DUMB/compare/2.21.1...2.22.0) (2026-09-02)


### ✨ Features

* **aiostreams:** add managed OCI service integration ([0f61755](https://github.com/I-am-PUID-0/DUMB/commit/0f617555dea9ef2776295387080e117c7b96e2c5))
* **infinidysk:** add guarded SQLite-to-PostgreSQL migration ([e35ca25](https://github.com/I-am-PUID-0/DUMB/commit/e35ca2530fbe94a70006328f6048a9cb74ff12c6))
* **infinidysk:** validate db-contract provenance during PostgreSQL migration ([2a6426d](https://github.com/I-am-PUID-0/DUMB/commit/2a6426df1538d5139cb37d7d8238d17dacca28b2))


### 🐛 Bug Fixes

* **cli-debrid:** prevent mixed source trees during updates ([c3d6e86](https://github.com/I-am-PUID-0/DUMB/commit/c3d6e8681fc98498eaa7c181ca332d64969d2c9e))
* **infinidysk:** allow proven post-cutover runtime updates and support v1.2.5 ([88b5d8b](https://github.com/I-am-PUID-0/DUMB/commit/88b5d8b18aad03393a2f5460036c72b477f4d9f0))
* **infinidysk:** honor explicit configured-source installs ([2294e41](https://github.com/I-am-PUID-0/DUMB/commit/2294e416b3b45de0e5dd1d491ab70353e9e449d0))
* **infinidysk:** match PostgreSQL timestamp rounding in migration digests ([68ca0ab](https://github.com/I-am-PUID-0/DUMB/commit/68ca0aba38493866606d71125e764a653bbff31e))
* **infinidysk:** normalize timestamp precision during migration validation ([1871fc8](https://github.com/I-am-PUID-0/DUMB/commit/1871fc8e3e40b2091128a9f47e85850e4fdc028b))
* **infinidysk:** preserve native runtime version labels ([170adf5](https://github.com/I-am-PUID-0/DUMB/commit/170adf5802e823035a42404a5fe86c75f2bc08a3)), closes [#328](https://github.com/I-am-PUID-0/DUMB/issues/328)
* **infinidysk:** prevent startup lock stalls and unblock cleanup ([b9b660a](https://github.com/I-am-PUID-0/DUMB/commit/b9b660abaf33a213f641e88952ef7feaff57ed54))
* **infinidysk:** support the v1.2.3 PostgreSQL migration contract ([369c72c](https://github.com/I-am-PUID-0/DUMB/commit/369c72ccbc9f3995dcf7379385f17656544ef257))
* **onboarding:** start PostgreSQL before optional service migrations ([5aa1e2b](https://github.com/I-am-PUID-0/DUMB/commit/5aa1e2b550a588538e0b75d1ac1b4c45ca9da945))
* **plex:** repair nested config ownership before startup ([fdf2801](https://github.com/I-am-PUID-0/DUMB/commit/fdf2801c7a513ef10f1d4d7e9ccc0d88f75353ee)), closes [#326](https://github.com/I-am-PUID-0/DUMB/issues/326)
* **startup:** avoid migration admission deadlock on mount waits ([e8dc3b7](https://github.com/I-am-PUID-0/DUMB/commit/e8dc3b7e266f3e43119e4f35dfb4ab625555be57))


### 🤡 Other Changes

* **deps:** update dependencies ([c53c137](https://github.com/I-am-PUID-0/DUMB/commit/c53c1379f6e01ff613c305db5b6c80a91f4d6724))
* **deps:** update dependencies ([954fd81](https://github.com/I-am-PUID-0/DUMB/commit/954fd81e396a258e055081ecf14093095339c7a3))


### 🛠️ Build System

* **deps:** bump docker/setup-buildx-action from 4.2.0 to 4.3.0 ([#321](https://github.com/I-am-PUID-0/DUMB/issues/321)) ([160d5a1](https://github.com/I-am-PUID-0/DUMB/commit/160d5a150250d2e6238e9bbfe980b6cf07b52de7))
* **deps:** bump python-dotenv from 1.2.2 to 1.2.3 ([#322](https://github.com/I-am-PUID-0/DUMB/issues/322)) ([cb9114d](https://github.com/I-am-PUID-0/DUMB/commit/cb9114dbc14167558ae3d9d9d6bc0d269feafb63))

## [2.21.1](https://github.com/I-am-PUID-0/DUMB/compare/2.21.0...2.21.1) (2026-08-19)


### 🐛 Bug Fixes

* **process:** surface optional service startup failures ([e1f7945](https://github.com/I-am-PUID-0/DUMB/commit/e1f7945d1389f28131b994fe63dd07e43f7b0b66))

## [2.21.0](https://github.com/I-am-PUID-0/DUMB/compare/2.20.0...2.21.0) (2026-08-19)


### ✨ Features

* **decypharr:** add Premiumize and honor DUMB onboarding ([e3ae0de](https://github.com/I-am-PUID-0/DUMB/commit/e3ae0dec9271a60b07970304fe43339cdd690646)), closes [#316](https://github.com/I-am-PUID-0/DUMB/issues/316)
* **runtime:** support relocatable native installations ([e1c64dc](https://github.com/I-am-PUID-0/DUMB/commit/e1c64dc05612abe66f18ff15fc0bba21cae96749)), closes [#312](https://github.com/I-am-PUID-0/DUMB/issues/312)


### 🐛 Bug Fixes

* **infinidysk:** return null when no migration job exists ([1f8727a](https://github.com/I-am-PUID-0/DUMB/commit/1f8727a67ca2af42ef4121661b11c2866b0d41c1))
* **mediastorm:** ffmpeg/probe linking issue ([#318](https://github.com/I-am-PUID-0/DUMB/issues/318)) ([f281202](https://github.com/I-am-PUID-0/DUMB/commit/f28120294853ccb4ba0c3c8567bfb56cb3728e02))

## [2.20.0](https://github.com/I-am-PUID-0/DUMB/compare/2.19.0...2.20.0) (2026-08-14)


### ✨ Features

* **infinidysk:** add guarded opt-in NzbDAV migration ([c7e2d20](https://github.com/I-am-PUID-0/DUMB/commit/c7e2d20530614f000aab8afbf5af4921a68ee2e3))
* **infinidysk:** harden namespace migration discovery and recovery ([963ff62](https://github.com/I-am-PUID-0/DUMB/commit/963ff62bde96070863e66a8055d41fbbcf8e642e))
* **migration:** harden InfiniDysk namespace cutover quiescence ([4f066f8](https://github.com/I-am-PUID-0/DUMB/commit/4f066f85b014e29594badce3765b0ee7aa17936e))


### 🐛 Bug Fixes

* **ci:** tolerate Go Docker image publication lag ([be97f70](https://github.com/I-am-PUID-0/DUMB/commit/be97f707c992b222f39696f17492c6206255a2ff))
* **infinidysk:** harden full namespace migration and rollback ([ca3a5f6](https://github.com/I-am-PUID-0/DUMB/commit/ca3a5f6e1a6ff44f3e877343ecf51cf14615617e))
* **infinidysk:** harden Plex library migration timeouts ([91ba33b](https://github.com/I-am-PUID-0/DUMB/commit/91ba33ba5b4f34344d3d48af82fc8435f816eceb))
* **mediastorm:** support amd64 jellyfin-ffmpeg OCI links ([#310](https://github.com/I-am-PUID-0/DUMB/issues/310)) ([403b6fc](https://github.com/I-am-PUID-0/DUMB/commit/403b6fc960ac7df2298c67c36505c89ce42ae217))
* **migration:** harden InfiniDysk rollback and retry safety ([699afa1](https://github.com/I-am-PUID-0/DUMB/commit/699afa1af5378f82f4ad21cddf4eec1900e356a0))
* **postgres:** harden config writes and migration stability ([a176ef3](https://github.com/I-am-PUID-0/DUMB/commit/a176ef380a8856250ed2098dfd4ed4001bc8ddff))
* **updates:** normalize blank release selectors to latest ([4cdbf7e](https://github.com/I-am-PUID-0/DUMB/commit/4cdbf7e5223c67002c8834d4d8495570c60a6d3c))


### 🤡 Other Changes

* **deps:** update dependencies ([8eff664](https://github.com/I-am-PUID-0/DUMB/commit/8eff664484d894ddce31aea113f581f19921beb2))


### 🛠️ Build System

* **deps-dev:** bump setuptools from 83.0.0 to 84.0.0 ([#309](https://github.com/I-am-PUID-0/DUMB/issues/309)) ([f8fedef](https://github.com/I-am-PUID-0/DUMB/commit/f8fedefc66998818fa81283ed34be1672ea82abd))

## [2.19.0](https://github.com/I-am-PUID-0/DUMB/compare/2.18.0...2.19.0) (2026-08-11)


### ✨ Features

* **infinidysk:** harden prebuilt installs and source fallback ([ea0d476](https://github.com/I-am-PUID-0/DUMB/commit/ea0d4763d2fe94ac394d72daffae115f18d520db))


### 🐛 Bug Fixes

* **mediastorm:** resolve dated releases through immutable OCI tags ([94d4f9a](https://github.com/I-am-PUID-0/DUMB/commit/94d4f9abba68351048f9e4bb199c3e7a74544a0f))
* **updates:** report configured branch targets for all source services ([757bd84](https://github.com/I-am-PUID-0/DUMB/commit/757bd845b60de631bbd15fd8b58e8e3b986f5742))
* **updates:** support frontend activation on Docker overlay layers ([1286b5d](https://github.com/I-am-PUID-0/DUMB/commit/1286b5d13fdf490e2bd6d0adb67c195ce8e4d1c9))
* **updates:** track configured frontend installs correctly ([cba5912](https://github.com/I-am-PUID-0/DUMB/commit/cba5912aef6a461385f1367ac7d09f490945f35f))

## [2.18.0](https://github.com/I-am-PUID-0/DUMB/compare/2.17.1...2.18.0) (2026-08-10)


### ✨ Features

* **logging:** support runtime API debug logging controls ([cc58e7c](https://github.com/I-am-PUID-0/DUMB/commit/cc58e7c226ddcad79534f95c1d32d89d0039d28c))
* **updates:** retain project notices and monitor API releases ([27c16f1](https://github.com/I-am-PUID-0/DUMB/commit/27c16f13fb44d669714a7374ff2f8058829a53b6))


### 🐛 Bug Fixes

* **updates:** make frontend self-updates transactional ([5865fd5](https://github.com/I-am-PUID-0/DUMB/commit/5865fd5ada58f1dc1b8b7d1dc186e69ad20d70a2))

## [2.17.1](https://github.com/I-am-PUID-0/DUMB/compare/2.17.0...2.17.1) (2026-08-10)


### 🐛 Bug Fixes

* **ai:** sync OpenAI lifecycle replacement guidance ([594d579](https://github.com/I-am-PUID-0/DUMB/commit/594d57996c72748384b053ce1b6fbfcabb47bc50))
* **maintainerr:** run Yarn build helpers as controller ([790fefd](https://github.com/I-am-PUID-0/DUMB/commit/790fefdbdfee9a27198c909fac035eaa55377a9c))
* **mediastorm:** use OCI digest for update discovery ([1de6671](https://github.com/I-am-PUID-0/DUMB/commit/1de6671ffe86cfac008ba98b0dd410315cb3f1f2))
* **nzbdav:** harden renamed prebuilt and source-build updates ([32af6cb](https://github.com/I-am-PUID-0/DUMB/commit/32af6cbbf34934501c7d6995b71972b382bd5f7f))
* **profilarr:** support the v2.1 source and build layout ([3eb2761](https://github.com/I-am-PUID-0/DUMB/commit/3eb27618eff0226cc0c3ae863d9c6f6e788f972c))
* **updates:** verify readiness for non-snapshot services ([d9bc554](https://github.com/I-am-PUID-0/DUMB/commit/d9bc5540431320ade09e391517c57641e69740b4))


### 🤡 Other Changes

* **deps:** update dependencies ([93ba681](https://github.com/I-am-PUID-0/DUMB/commit/93ba681a1cb45a6f02a8dae053371ac40b626094))

## [2.17.0](https://github.com/I-am-PUID-0/DUMB/compare/2.16.0...2.17.0) (2026-08-07)


### ✨ Features

* **process:** add guarded service reset and removal ([5fe894e](https://github.com/I-am-PUID-0/DUMB/commit/5fe894e65bb4973ec81b8aa559e37b45f6eb46ff))


### 🐛 Bug Fixes

* **seerr:** allow pnpm installs on DUMB's Node 24 runtime ([8256e1b](https://github.com/I-am-PUID-0/DUMB/commit/8256e1b94855a2298f5fd0996ec418a5052d6fc0))


### 🛠️ Build System

* **deps:** bump actions/upload-artifact from 4.6.2 to 7.0.1 ([185db57](https://github.com/I-am-PUID-0/DUMB/commit/185db57603a43105fa2c20555c46458ec93caf60)), closes [#301](https://github.com/I-am-PUID-0/DUMB/issues/301)

## [2.16.0](https://github.com/I-am-PUID-0/DUMB/compare/2.15.1...2.16.0) (2026-08-06)


### ✨ Features

* **nzbdav:** advertise DUMB as the InfiniDysk service provider ([8d6ed8a](https://github.com/I-am-PUID-0/DUMB/commit/8d6ed8ad25cc2bb980e2f81e4f4f19ff043a62ed))


### 🐛 Bug Fixes

* **media-protection:** prevent recovery before planned operations finish ([c81916c](https://github.com/I-am-PUID-0/DUMB/commit/c81916cd42d3b0330dd08dbad2156daaa791eac2))

## [2.15.1](https://github.com/I-am-PUID-0/DUMB/compare/2.15.0...2.15.1) (2026-08-06)


### 🐛 Bug Fixes

* **nzbdav:** migrate to InfiniDysk and tighten media protection ([18743cd](https://github.com/I-am-PUID-0/DUMB/commit/18743cd78966ffac156f2e4d75c42c883804fb58))

## [2.15.0](https://github.com/I-am-PUID-0/DUMB/compare/2.14.0...2.15.0) (2026-08-05)


### ✨ Features

* **updates:** add transactional installs and verified caching ([5b6414d](https://github.com/I-am-PUID-0/DUMB/commit/5b6414d8702b1836561c75696ed0ce7a8f64446c))

## [2.14.0](https://github.com/I-am-PUID-0/DUMB/compare/2.13.0...2.14.0) (2026-08-04)


### ✨ Features

* **media-protection:** safeguard libraries during storage outages ([dabc05d](https://github.com/I-am-PUID-0/DUMB/commit/dabc05d50e40d6714b19ca4e87d0aab0cc746906))
* **profilarr:** support v1 and v2 runtimes ([bd2b633](https://github.com/I-am-PUID-0/DUMB/commit/bd2b6335e3d913cf8b415576f58303edf626e6aa))
* **rclone:** add NzbDAV streaming optimizer ([d94f718](https://github.com/I-am-PUID-0/DUMB/commit/d94f7181e16584f3eba7082f78da69aa666a53ef))
* **rclone:** expose optimizer setting roles and verify cleanup ([994af0a](https://github.com/I-am-PUID-0/DUMB/commit/994af0a89643dc626bf7301f4aa29ac29ec652d5))
* **rclone:** harden optimizer recommendations and production mount restarts ([af2ab9c](https://github.com/I-am-PUID-0/DUMB/commit/af2ab9c84c3be76e12c0664b3c8e99125fd76324))
* **updates:** add scheduled check-only update mode ([0ed20bb](https://github.com/I-am-PUID-0/DUMB/commit/0ed20bb7e762f09344aa259b9ad27a4f9a0fca3c))
* **updates:** expose dashboard update inventory metadata ([b819929](https://github.com/I-am-PUID-0/DUMB/commit/b81992937d450017e418e43baa6cedd929db37bb))


### 🐛 Bug Fixes

* **ci:** harden AI lifecycle checks and bump Ruff ([1499894](https://github.com/I-am-PUID-0/DUMB/commit/14998940f6b935337faeaad1ddd3b5ba3ac20c83))
* **deps:** upgrade cryptography to 50.0.0 ([ee28c2d](https://github.com/I-am-PUID-0/DUMB/commit/ee28c2dcddb37164164d9dce94252af50629f60b))
* **deps:** upgrade cryptography to 50.0.0 ([994af0a](https://github.com/I-am-PUID-0/DUMB/commit/994af0a89643dc626bf7301f4aa29ac29ec652d5))
* **nzbdav:** support Git tags without GitHub releases ([39a5745](https://github.com/I-am-PUID-0/DUMB/commit/39a5745b0ecf41f83753b868bee594dc9436d40b))
* **nzbdav:** track moving release tags automatically ([a0d112e](https://github.com/I-am-PUID-0/DUMB/commit/a0d112edae0d000dfa1c16337517bb1965156298))
* **rclone:** discover optimizer media from active NzbDAV categories ([c3aba29](https://github.com/I-am-PUID-0/DUMB/commit/c3aba29f622422697db6f02c3b0d969ee2ffe11e))
* **rclone:** harden tracing and content selection ([8cd4506](https://github.com/I-am-PUID-0/DUMB/commit/8cd450697bda5b43e56ce8f8ce51920ea7b4ada0))


### 🤡 Other Changes

* **deps:** update dependencies ([1441473](https://github.com/I-am-PUID-0/DUMB/commit/1441473e46b20f2bafb12d25a2baba4f1792ce9b))

## [2.13.0](https://github.com/I-am-PUID-0/DUMB/compare/2.12.2...2.13.0) (2026-08-01)


### ✨ Features

* **auth:** add managed Authelia and OIDC integration ([2da5af2](https://github.com/I-am-PUID-0/DUMB/commit/2da5af27360c28dc8c346d0de7880e0994d11156))


### 🐛 Bug Fixes

* **ci:** isolate auth configuration during tests ([37a37b6](https://github.com/I-am-PUID-0/DUMB/commit/37a37b637836110cb867500abbaf3aa83bcca613))
* **ci:** use a valid job-level auth config path ([61cea93](https://github.com/I-am-PUID-0/DUMB/commit/61cea937c9217200708d12542f4e07072d757b09))
* **docker:** support latest pgAdmin setuptools metadata ([a0ebf5c](https://github.com/I-am-PUID-0/DUMB/commit/a0ebf5c1ffc7e878ab3e0bb8f9ffa5fbdb35ccf7))
* **logs:** make incremental reads safe across file rollover ([109884a](https://github.com/I-am-PUID-0/DUMB/commit/109884ae13cfcbe8aca089a3ad5dab98f6443bd7))

## [2.12.2](https://github.com/I-am-PUID-0/DUMB/compare/2.12.1...2.12.2) (2026-07-30)


### 🐛 Bug Fixes

* **postgres:** use configured role for readiness probes ([0ba24ef](https://github.com/I-am-PUID-0/DUMB/commit/0ba24efe6bf11de718b354671797873b87454aa3))


### 🤡 Other Changes

* **deps:** update dependencies ([5e550b5](https://github.com/I-am-PUID-0/DUMB/commit/5e550b5bd52b81385b1e52e69fd98baab5ffee81))

## [2.12.1](https://github.com/I-am-PUID-0/DUMB/compare/2.12.0...2.12.1) (2026-07-29)


### 🐛 Bug Fixes

* **health:** recognize native service responses and gate rclone RC probes ([e1e59a4](https://github.com/I-am-PUID-0/DUMB/commit/e1e59a4038f23ed5361c965f2370dcf5957a9b01))
* **security:** reject root managed-service IDs ([bfd86fd](https://github.com/I-am-PUID-0/DUMB/commit/bfd86fd633ede4c2a59fb8b919341c5a9f6dc28a))

## [2.12.0](https://github.com/I-am-PUID-0/DUMB/compare/2.11.1...2.12.0) (2026-07-29)


### ✨ Features

* **health:** add application-aware service health probes ([59ee217](https://github.com/I-am-PUID-0/DUMB/commit/59ee217036c993a299510a407a63eae9c62262b7))
* **process:** expose NzbDAV sponsorship metadata ([0f131d0](https://github.com/I-am-PUID-0/DUMB/commit/0f131d0e2eded632b56dabf76c3a1f434c20da35))
* **startup:** add readiness-aware service lifecycle ([93ac964](https://github.com/I-am-PUID-0/DUMB/commit/93ac9640386c89acbf17f473ab978765f9e010ca))


### 🐛 Bug Fixes

* **mediastorm:** classify restored first-login credentials ([83cef39](https://github.com/I-am-PUID-0/DUMB/commit/83cef391c63e8ccc20cb12fb5cb04b577c9ddf8e))
* **nzbdav:** avoid walking runtime data during source discovery ([54cb293](https://github.com/I-am-PUID-0/DUMB/commit/54cb293a7385b191c317e82c8e6df5575f53739f))
* **security:** eliminate remaining CodeQL path and socket flows ([156d789](https://github.com/I-am-PUID-0/DUMB/commit/156d789a24ab70a86d3008c82c648e4debc0711e))
* **security:** resolve CodeQL path, credential, and socket findings ([3ada0d1](https://github.com/I-am-PUID-0/DUMB/commit/3ada0d12092f81a09bb7dae2f73056f8f42170cd))
* **security:** restrict port probes to explicit loopback addresses ([596d569](https://github.com/I-am-PUID-0/DUMB/commit/596d56907b58a2cbf464f0c7887b06363d73c61b))


### 📖 Documentation

* **legal:** record dmbdb GPL licensing ([22fed97](https://github.com/I-am-PUID-0/DUMB/commit/22fed979509cbb5e927bce885fd4746bb2dbe391))


### 🛠️ Build System

* **deps:** refresh Python and Docker workflow dependencies ([f5657b9](https://github.com/I-am-PUID-0/DUMB/commit/f5657b9b8ebf9ea28c7d026202fefcf10450a3c1))
* **deps:** refresh Python and Docker workflow dependencies ([496f477](https://github.com/I-am-PUID-0/DUMB/commit/496f477f0e9c7b900bf6a1d7849ade2e22e5222c))

## [2.11.1](https://github.com/I-am-PUID-0/DUMB/compare/2.11.0...2.11.1) (2026-07-27)


### 🐛 Bug Fixes

* **websocket:** serialize sends and complete DUMB rebrand ([e400639](https://github.com/I-am-PUID-0/DUMB/commit/e400639db30d71d5db2d6968b0b3529232d65b4e))


### 🤡 Other Changes

* **deps:** update fastapi to version 0.140.0 ([8fd3395](https://github.com/I-am-PUID-0/DUMB/commit/8fd33954549adb438f131a1b34a1c66383ad4fb4))
* **metadata:** improve DUMB project discoverability ([0ea52f2](https://github.com/I-am-PUID-0/DUMB/commit/0ea52f218dc90ec7506a8c4c09bafde394e1c165))

## [2.11.0](https://github.com/I-am-PUID-0/DUMB/compare/2.10.0...2.11.0) (2026-07-24)


### ✨ Features

* **ai:** add evidence-backed diagnostics and local docs context ([feac22b](https://github.com/I-am-PUID-0/DUMB/commit/feac22bd551500ed3d093c48584795737d9a4611))
* **ai:** add Gemini profiles and lifecycle-aware model discovery ([f835a09](https://github.com/I-am-PUID-0/DUMB/commit/f835a0909ff65779690a4ae0c7a32af2e34bebcb))
* **mediastorm:** expose generated initial admin password ([80cc77c](https://github.com/I-am-PUID-0/DUMB/commit/80cc77c4c475c7eed99ad1fcb5beee1c67f77717))
* **metrics:** add optional Plex cloud status monitoring ([f2d5c72](https://github.com/I-am-PUID-0/DUMB/commit/f2d5c72334cb68b31218a1e7f334ade1af14d4e9))
* **services:** add immutable GitHub commit SHA pinning ([64abbfc](https://github.com/I-am-PUID-0/DUMB/commit/64abbfcb8c6340553648b77a2fc2a5f66a5bb537))


### 🐛 Bug Fixes

* **altmount:** harden ownership and Arr integration synchronization ([feac22b](https://github.com/I-am-PUID-0/DUMB/commit/feac22bd551500ed3d093c48584795737d9a4611))
* **auto-update:** preserve commit pins across direct update operations ([7814e22](https://github.com/I-am-PUID-0/DUMB/commit/7814e227ac125f5dffef2b1dfe7d33440c8e6240))
* **config:** safely handle text-mode XML service updates ([f82575e](https://github.com/I-am-PUID-0/DUMB/commit/f82575e7a0710cf4c2f487ed9f7e7131ee147bac))
* harden update targeting and runtime diagnostics ([4593c8d](https://github.com/I-am-PUID-0/DUMB/commit/4593c8d3cd4460b7b448207c88fac3a753df5985))
* **logging:** redact sensitive service-log data at every output boundary ([eb3b54f](https://github.com/I-am-PUID-0/DUMB/commit/eb3b54f4d9397a36d93fbff9a7e40aca1f2b8f05))
* **prowlarr:** use the configured instance URL for applications ([feac22b](https://github.com/I-am-PUID-0/DUMB/commit/feac22bd551500ed3d093c48584795737d9a4611))
* **updates:** install configured commit pins without stale cache skips ([e4526dd](https://github.com/I-am-PUID-0/DUMB/commit/e4526dd0b648c9649d6de62c664978fbe54ccf7d))


### 🛠️ Build System

* **deps:** bump docker/login-action from 4.5.0 to 4.5.1 ([eced9dc](https://github.com/I-am-PUID-0/DUMB/commit/eced9dc850d8fd5023e8ae8015628dfa1296ebc0)), closes [#277](https://github.com/I-am-PUID-0/DUMB/issues/277)
* **deps:** refresh Python and Docker workflow dependencies ([8c1a483](https://github.com/I-am-PUID-0/DUMB/commit/8c1a483f806d1072b339f7e3e321e73574ee02de))

## [2.10.0](https://github.com/I-am-PUID-0/DUMB/compare/2.9.2...2.10.0) (2026-07-22)


### ✨ Features

* **nzbdav:** configure collision-safe rclone RC ([5d2168b](https://github.com/I-am-PUID-0/DUMB/commit/5d2168bd13998bce5016c8ef3568b66935e15dd0))


### 🐛 Bug Fixes

* **api:** report accurate health for the DUMB API process ([7d54b7a](https://github.com/I-am-PUID-0/DUMB/commit/7d54b7ad6bf781430cc344c814148cbd9da041b1)), closes [#275](https://github.com/I-am-PUID-0/DUMB/issues/275)
* **mediastorm:** expose version metadata to the application ([99543d6](https://github.com/I-am-PUID-0/DUMB/commit/99543d646a72098a2cd7a0f0a617dbee53848cc9))
* **tests:** add missing chown patch in RcloneSetupTests ([c62f499](https://github.com/I-am-PUID-0/DUMB/commit/c62f499858a459dcc118571fe91b2d63a0efe7fb))

## [2.9.2](https://github.com/I-am-PUID-0/DUMB/compare/2.9.1...2.9.2) (2026-07-22)


### 🐛 Bug Fixes

* **decypharr:** restore FUSE headers for branch builds ([86a4925](https://github.com/I-am-PUID-0/DUMB/commit/86a4925af3ec007d2ce8013de2c4511795946c30))
* **mediastorm:** support current OCI runtime layout ([8e2aaad](https://github.com/I-am-PUID-0/DUMB/commit/8e2aaade02db1d675e47b6fbe4d3701842126492))


### 🤡 Other Changes

* **deps:** update dependencies ([b13c59a](https://github.com/I-am-PUID-0/DUMB/commit/b13c59acf4590a9706743450af2410f6e46b2c9b))

## [2.9.1](https://github.com/I-am-PUID-0/DUMB/compare/2.9.0...2.9.1) (2026-07-22)


### 🐛 Bug Fixes

* **pgadmin:** propagate immediate startup failures ([bc09092](https://github.com/I-am-PUID-0/DUMB/commit/bc090929e36ded254f6ce564389a3edd4646cb02))
* **postgres:** initialize managed clusters with UTF-8 encoding ([45b6854](https://github.com/I-am-PUID-0/DUMB/commit/45b68540e8b156933679794d2c3413698968cc45))

## [2.9.0](https://github.com/I-am-PUID-0/DUMB/compare/2.8.0...2.9.0) (2026-07-21)


### ✨ Features

* **maintainerr:** add optional service integration ([b0b2307](https://github.com/I-am-PUID-0/DUMB/commit/b0b2307a0f7d09e250b708f4a489cbc7282fdc47)), closes [#262](https://github.com/I-am-PUID-0/DUMB/issues/262)
* **mediastorm:** add verified OCI runtime installation ([4d0f96a](https://github.com/I-am-PUID-0/DUMB/commit/4d0f96a4d506b16f8794de5eaa70668f44aefd87)), closes [#263](https://github.com/I-am-PUID-0/DUMB/issues/263)
* **metrics:** support selectable filesystems and network interfaces ([9edfa4f](https://github.com/I-am-PUID-0/DUMB/commit/9edfa4f4e69018af9d4a9ef031a3054b53c45dfc))
* **postgres:** expand guarded SQLite migration support ([5cbf505](https://github.com/I-am-PUID-0/DUMB/commit/5cbf5059f1b3b4ad43d5b332e45bae1ea0b4acb7))


### 🐛 Bug Fixes

* **altmount:** install release binary during updates ([e43e151](https://github.com/I-am-PUID-0/DUMB/commit/e43e151e15a3b2aead6af430337f56738d1b6e79))
* **altmount:** recover safely from stale mount paths ([68b809d](https://github.com/I-am-PUID-0/DUMB/commit/68b809d22068eb9e32e2409e20bdf778807f29c8))
* **devcontainer:** install Maintainerr canvas dependencies ([932ccec](https://github.com/I-am-PUID-0/DUMB/commit/932ccec89bf766b5e5af470a00f9ceff2a865010)), closes [#262](https://github.com/I-am-PUID-0/DUMB/issues/262)
* **maintainerr:** make Yarn cache root configurable ([9bdf5a7](https://github.com/I-am-PUID-0/DUMB/commit/9bdf5a789adb858c0d285fef1cf69f4cbc56eb96)), closes [#262](https://github.com/I-am-PUID-0/DUMB/issues/262)
* **mediastorm:** create managed database when PostgreSQL is already running ([35bb98d](https://github.com/I-am-PUID-0/DUMB/commit/35bb98dbb4495f1d7d467bdf9c4af85b36049154))


### 🤡 Other Changes

* **workflows:** update actions/checkout to v7.0.1 across all workflow files ([db73b18](https://github.com/I-am-PUID-0/DUMB/commit/db73b185e64eb953d5f9ea3287d5ee415e34c979))

## [2.8.0](https://github.com/I-am-PUID-0/DUMB/compare/2.7.0...2.8.0) (2026-07-20)


### ✨ Features

* **arr:** add guided SQLite-to-PostgreSQL migration workflow ([bbee474](https://github.com/I-am-PUID-0/DUMB/commit/bbee474a3cc6ab00440e39c01060003d3175af85))
* **bazarr:** add optional managed deployment ([60f833a](https://github.com/I-am-PUID-0/DUMB/commit/60f833a3fd90cbfdc670482e005f1e42affa0b6e)), closes [#55](https://github.com/I-am-PUID-0/DUMB/issues/55)
* **database-health:** monitor all supported service data stores ([0818bb3](https://github.com/I-am-PUID-0/DUMB/commit/0818bb35501d58680d523b0d9e7b008e6b5a59f6))
* **devcontainer:** enhance Git identity configuration in setup script and update contributing guidelines ([3bd0aa5](https://github.com/I-am-PUID-0/DUMB/commit/3bd0aa51dfd42c63468b8491298fc73e56f277de))
* **metrics:** add database filesystem pressure telemetry ([5b4e53a](https://github.com/I-am-PUID-0/DUMB/commit/5b4e53ab958f089704db82b1a068070ab2120908))
* **metrics:** add opt-in per-service database health monitoring ([c367b97](https://github.com/I-am-PUID-0/DUMB/commit/c367b976061ac93d9c475a968a27b8e81fca9f14))
* **metrics:** allow per-service network storage score overrides ([e564fa0](https://github.com/I-am-PUID-0/DUMB/commit/e564fa0e0ec9a25a99edd4a582e9d36b23e5cb6e))
* **nzbdav:** default to maintained fork and expose migration progress ([62e5afb](https://github.com/I-am-PUID-0/DUMB/commit/62e5afb56e9b525c3451301812b1aae0ef3a9f99))
* **observability:** add persistent metrics and notifications ([4b09566](https://github.com/I-am-PUID-0/DUMB/commit/4b095661331c46c21d805a24f97f69323e7b0faf))
* **startup:** start the control plane before service preinstall ([99b6399](https://github.com/I-am-PUID-0/DUMB/commit/99b639982f5e237f6a8f054d362940fdd0d1ab95))


### 🐛 Bug Fixes

* **arr:** recover from Ubuntu 26.04 openat2 extraction failures ([cd584fd](https://github.com/I-am-PUID-0/DUMB/commit/cd584fdc325feb1bb7e1611ee17bb9d7b1a317bf))
* **build:** update fixable Python dependencies for Ubuntu 26.04 ([e5980f2](https://github.com/I-am-PUID-0/DUMB/commit/e5980f20388504d06ec664be97848874a0bc92c7))
* **dependencies:** update lxml version constraint to include CVE-2026-41066 fix ([991d0b1](https://github.com/I-am-PUID-0/DUMB/commit/991d0b12e53d443a977fc2fe29c263ce24867255))
* **devcontainer:** update image reference to remove digest for Ubuntu 26.04 ([c2abf6e](https://github.com/I-am-PUID-0/DUMB/commit/c2abf6ee7c9ed44e5decef3e57d3d81cc65053ae))
* **dotnet:** preserve system PATH for managed SDK installs ([c93e294](https://github.com/I-am-PUID-0/DUMB/commit/c93e294af48ab2027dc36afc70ac55f77c1e4915))
* **notifications:** prevent SQLite locks from aborting DUMB startup ([7d53d4c](https://github.com/I-am-PUID-0/DUMB/commit/7d53d4c047eb65244a4cf34c4ab3f600d7a77adf))
* **setup:** harden service installation and startup recovery ([af34ace](https://github.com/I-am-PUID-0/DUMB/commit/af34acedaf9e834906bfb39088957fef5bcb8114))
* **startup:** preserve control plane and harden service preinstall failures ([8d5db22](https://github.com/I-am-PUID-0/DUMB/commit/8d5db22eefa44e1cfbe10ddd0050b5b39adc2b1d))
* **zilean:** support .NET 10 across image and runtime installs ([9b7ba3c](https://github.com/I-am-PUID-0/DUMB/commit/9b7ba3c8caee4721c9216afe47285284a69d16b0))


### 🤡 Other Changes

* **deps:** add setuptools version 83.0.0 to project dependencies ([6610aed](https://github.com/I-am-PUID-0/DUMB/commit/6610aede10346603a3beac99db60e0b7b4849f03))
* **deps:** update dependencies ([3ab2515](https://github.com/I-am-PUID-0/DUMB/commit/3ab25152870636b3a4077a465c974f83fab06f2e))
* **deps:** update dependencies ([56ae437](https://github.com/I-am-PUID-0/DUMB/commit/56ae43798298ade7d109c33c1151a1908b556374))
* **deps:** update dependencies ([5753d4d](https://github.com/I-am-PUID-0/DUMB/commit/5753d4d0999bce519c6499e7e5b66c7c416339e0))
* **deps:** update dependencies ([4bacf62](https://github.com/I-am-PUID-0/DUMB/commit/4bacf62c16c6f0b3237999d19c18d21dca4f64a8))
* **docker:** enhance Dockerfile and CI workflow with additional version arguments and improved caching ([52cd3e2](https://github.com/I-am-PUID-0/DUMB/commit/52cd3e26ccb38c66ac629dc58656092e410788f0))
* **docker:** enhance Dockerfile with caching and update workflow for unified cache management ([005825e](https://github.com/I-am-PUID-0/DUMB/commit/005825e6dca47efe0740f9f848e1fafdd1a9e5c1))
* **docker:** integrate shared BuildKit for improved caching and build verification ([f8ae4ab](https://github.com/I-am-PUID-0/DUMB/commit/f8ae4ab3fcabc2e3c82026ba35e8ad6613b0a32e))
* **docker:** update base image to Ubuntu 26.04 and adjust APT configuration ([9947a5d](https://github.com/I-am-PUID-0/DUMB/commit/9947a5d9afba37f31bb6c6461edebf4016c195ee))


### 📖 Documentation

* **readme:** simplify the feature overview ([4438512](https://github.com/I-am-PUID-0/DUMB/commit/44385129e218277b1d918c93c31e46340448f384))


### 🚀 CI/CD Pipeline

* **devcontainer:** refactor Dockerfile and setup workspace script; remove old Ubuntu 26.04 config ([0fe2439](https://github.com/I-am-PUID-0/DUMB/commit/0fe24394e59086fa63a075c540e52235b0058b4a))


### 🛠️ Refactors

* remove plex_debrid integration and related configurations ([5c6caca](https://github.com/I-am-PUID-0/DUMB/commit/5c6caca8e18ba4a56af32ff0e59d6f630a965a2a))


### 🛠️ Build System

* **deps:** update Python and GitHub Actions dependencies ([e740466](https://github.com/I-am-PUID-0/DUMB/commit/e740466a00a3e9beb6280a190f21ae9f0c688577))
* **node:** upgrade shared runtime to Node.js 24 ([8930825](https://github.com/I-am-PUID-0/DUMB/commit/8930825aa0abbc2e354e147c2017af991d006fa8))

## [2.7.0](https://github.com/I-am-PUID-0/DUMB/compare/2.6.0...2.7.0) (2026-06-21)


### ✨ Features

* **ai:** add optional AI diagnostics backend ([aa96de6](https://github.com/I-am-PUID-0/DUMB/commit/aa96de612bf3af7c45817799db9ab2df6caa47ed))


### 🐛 Bug Fixes

* **arr_postgres:** implement flag management for PostgreSQL instances and add tests ([5a165c0](https://github.com/I-am-PUID-0/DUMB/commit/5a165c08ecb1c541233f63339fb4b9e541f49258))
* **pnpm:** allow lockfile refresh during runtime installation ([f2c10dd](https://github.com/I-am-PUID-0/DUMB/commit/f2c10ddde80f9070736b501836d096ab40c2c474))
* **prowlarr:** enhance custom indexer handling and add Zilean Torznab support ([f454ce8](https://github.com/I-am-PUID-0/DUMB/commit/f454ce8304db639a978b610b5544b06bfdbb42f9))
* **prowlarr:** remove category handling from Zilean definition processing ([80f503a](https://github.com/I-am-PUID-0/DUMB/commit/80f503a8965c6be852c5bd3c4370b90a53ab0ab1))
* **release:** add target SHA to release creation command ([f8ac1e7](https://github.com/I-am-PUID-0/DUMB/commit/f8ac1e747611d94e0857af2e987831f00f5eccce))


### 🛠️ Build System

* **deps:** bump actions/checkout from 6.0.3 to 7.0.0 ([#235](https://github.com/I-am-PUID-0/DUMB/issues/235)) ([dcff3c1](https://github.com/I-am-PUID-0/DUMB/commit/dcff3c134f010d34632e9cf875993d4f7307d516))

## [2.6.0](https://github.com/I-am-PUID-0/DUMB/compare/2.5.0...2.6.0) (2026-06-17)


### ✨ Features

* **altmount:** add AltMount core service automation ([9b5d2c2](https://github.com/I-am-PUID-0/DUMB/commit/9b5d2c267ff4a19fbbc948372e7bc2a25c0a3fe1))
* **arr:** add optional PostgreSQL mode for supported Arr services ([934316e](https://github.com/I-am-PUID-0/DUMB/commit/934316eb2bf9bcd8321271f4b84a48d9614bedda)), closes [#156](https://github.com/I-am-PUID-0/DUMB/issues/156)
* enhance _collect_arr_entries to preserve existing download_uncached state ([b5ff6eb](https://github.com/I-am-PUID-0/DUMB/commit/b5ff6eb4bbefc26e90a68f3c830cb28255ac2a81))


### 🐛 Bug Fixes

* **auth:** handle invalid PyJWT tokens ([a601afc](https://github.com/I-am-PUID-0/DUMB/commit/a601afc5b2768019818106b6edf3e5f013dc26b7))
* **config:** enhance config loading with path resolution and defaults ([76c7f2c](https://github.com/I-am-PUID-0/DUMB/commit/76c7f2c12c1ba67009b30cf423d1ddb0658a7cde))
* **config:** normalize legacy riven_backend configuration and add validation tests ([b2999ba](https://github.com/I-am-PUID-0/DUMB/commit/b2999baf683e81149c5386add6d527b4fa1e6339))
* **config:** preserve direct rclone credentials across restarts ([9656b48](https://github.com/I-am-PUID-0/DUMB/commit/9656b485499052a3004c300a2ac16dda96816497))
* **download:** prevent archive extraction path traversal ([1466afe](https://github.com/I-am-PUID-0/DUMB/commit/1466afe3859b2652514ef95d5d88aecdabf26835))
* **logger:** improve log directory creation and permissions handling ([0f69c42](https://github.com/I-am-PUID-0/DUMB/commit/0f69c4230f11936cfa8dcfa77e7a9f18e5a5d29e))
* **logger:** redact common credential fields in subprocess logs ([8804f92](https://github.com/I-am-PUID-0/DUMB/commit/8804f92fc20dd08a55cb8222b6db564d3494b7b8))
* **prowlarr:** repair custom indexer sync for Whisparr ([b23fa76](https://github.com/I-am-PUID-0/DUMB/commit/b23fa767378e4bf5510339034c1538bb9de38785))
* **security:** remove shell usage from user password setup ([14e8b9c](https://github.com/I-am-PUID-0/DUMB/commit/14e8b9c4679bef32c09a1a68b40018aedfc334dd))
* **security:** replace exec parsing with AST literals ([16dd73f](https://github.com/I-am-PUID-0/DUMB/commit/16dd73fd660aaa94130eb27515c0a577b9537ef5))
* **security:** require timeouts for requests calls ([f2126e1](https://github.com/I-am-PUID-0/DUMB/commit/f2126e188f1f38443d1111f4248ec57345af80b7))
* **security:** use defusedxml for XML parsing ([a7f59e2](https://github.com/I-am-PUID-0/DUMB/commit/a7f59e2d551e74d13ff043479bb90efa58350944))
* **security:** validate urllib URL schemes ([6905d7b](https://github.com/I-am-PUID-0/DUMB/commit/6905d7bcc50e5a9c52b4d0c2757c08363ae315b8))
* **tests:** add unit test for AltMount version check and update version handling ([89ed8f2](https://github.com/I-am-PUID-0/DUMB/commit/89ed8f21c8625fe6d371ab27f980a8907422ea56))
* update formatting logic in category handling for prowlarr settings ([b5ff6eb](https://github.com/I-am-PUID-0/DUMB/commit/b5ff6eb4bbefc26e90a68f3c830cb28255ac2a81)), closes [#223](https://github.com/I-am-PUID-0/DUMB/issues/223)
* update query parameter handling in prowlarr settings ([f263cfe](https://github.com/I-am-PUID-0/DUMB/commit/f263cfef12d35f5a57ccc91bafeff75dc6c294ef))


### 🤡 Other Changes

* **config:** refresh env example for rclone credentials ([1d09fcc](https://github.com/I-am-PUID-0/DUMB/commit/1d09fcc953c615a167fba60926166935b19b3181))
* **deps:** add pre-commit dependency to dev group in pyproject.toml ([74b35cb](https://github.com/I-am-PUID-0/DUMB/commit/74b35cb46a2cd3e1a759ca8856776332b6a1b0c9))
* **deps:** update dependencies ([0579533](https://github.com/I-am-PUID-0/DUMB/commit/057953395329a86ff9fdfd49bd86e0752160fee1))
* **deps:** update dependencies ([c89031d](https://github.com/I-am-PUID-0/DUMB/commit/c89031dac64829e7cb230595870b452d93499553))
* **deps:** update dependencies to latest versions ([5e0f224](https://github.com/I-am-PUID-0/DUMB/commit/5e0f2243c1da6450144dc5f3e95fcf347355d622))
* **deps:** update poetry.lock with new development dependencies ([74b35cb](https://github.com/I-am-PUID-0/DUMB/commit/74b35cb46a2cd3e1a759ca8856776332b6a1b0c9))
* **docker:** verify required dockerignore patterns ([aa50c5d](https://github.com/I-am-PUID-0/DUMB/commit/aa50c5dcfecbbc95697dc38ddb6678eb53a3f0be))
* **env:** add make targets for env example generation ([20c5cfb](https://github.com/I-am-PUID-0/DUMB/commit/20c5cfb7a5ebc9d7c0e9e10de399ef78f4474461))
* **env:** generate env example from config defaults ([1bf4189](https://github.com/I-am-PUID-0/DUMB/commit/1bf418952ff4d0d624c172bdb3e974dca8a0a138))
* **pre-commit:** create .pre-commit-config.yaml for local hooks ([74b35cb](https://github.com/I-am-PUID-0/DUMB/commit/74b35cb46a2cd3e1a759ca8856776332b6a1b0c9))
* **security:** add backend security validation gates and hardening tests ([a40a62e](https://github.com/I-am-PUID-0/DUMB/commit/a40a62e36ce00e1c2f4189721959dc493c096214))
* **security:** add dependency vulnerability audit target ([de80084](https://github.com/I-am-PUID-0/DUMB/commit/de800845dfb234acd2095d12698d209772acec03))


### 📖 Documentation

* add Black formatting instructions to contributing guidelines ([b5ff6eb](https://github.com/I-am-PUID-0/DUMB/commit/b5ff6eb4bbefc26e90a68f3c830cb28255ac2a81))
* add repository agent guidelines ([#230](https://github.com/I-am-PUID-0/DUMB/issues/230)) ([3304d32](https://github.com/I-am-PUID-0/DUMB/commit/3304d32522b3df5e95c826a3ec7b46565a885a3d))
* **CONTRIBUTING:** update local checks section for pre-commit hooks installation instructions ([74b35cb](https://github.com/I-am-PUID-0/DUMB/commit/74b35cb46a2cd3e1a759ca8856776332b6a1b0c9))


### 🚀 CI/CD Pipeline

* **devcontainer:** add pre-commit hooks installation to postCreateCommand ([74b35cb](https://github.com/I-am-PUID-0/DUMB/commit/74b35cb46a2cd3e1a759ca8856776332b6a1b0c9))


### 🔧 Testing

* **api:** add API state update notice coverage ([f3db11b](https://github.com/I-am-PUID-0/DUMB/commit/f3db11ba99d47b5ea0c6b845768a90c3d389890c))
* **auth:** add dependency auth coverage ([53fd30d](https://github.com/I-am-PUID-0/DUMB/commit/53fd30d1a8418e0f91db819d7aea53b161344599))
* **auth:** add token and password utility coverage ([a601afc](https://github.com/I-am-PUID-0/DUMB/commit/a601afc5b2768019818106b6edf3e5f013dc26b7))
* **ci:** add backend verification gates and regression coverage ([3dace09](https://github.com/I-am-PUID-0/DUMB/commit/3dace09f3de0d7e71f0c07558fb04211cc4542e1))
* **ci:** cover project verification guards ([a43de44](https://github.com/I-am-PUID-0/DUMB/commit/a43de44a59250a31ca7ff1a538bc3130068e37ae))
* **config:** add schema validation coverage ([ca3c1e4](https://github.com/I-am-PUID-0/DUMB/commit/ca3c1e4c1ece275defebd21c5a96ef0bfa1d0fcd))
* **config:** cover config update validation behavior ([ea992ba](https://github.com/I-am-PUID-0/DUMB/commit/ea992ba37097186a1441a0cc3a0fc2fe3c67f7d1))
* **config:** cover service UI direct URL normalization ([53f1269](https://github.com/I-am-PUID-0/DUMB/commit/53f1269cd19198cabbb0747467177ae0c504f817))
* **dependencies:** cover shared dependency wiring ([5ed1bae](https://github.com/I-am-PUID-0/DUMB/commit/5ed1bae3237fb4b1866b54a933c21674474693c0))
* **download:** add archive extraction traversal coverage ([1466afe](https://github.com/I-am-PUID-0/DUMB/commit/1466afe3859b2652514ef95d5d88aecdabf26835))
* **logger:** add credential redaction coverage ([8804f92](https://github.com/I-am-PUID-0/DUMB/commit/8804f92fc20dd08a55cb8222b6db564d3494b7b8))
* **process:** add response sanitizer coverage ([aac58ea](https://github.com/I-am-PUID-0/DUMB/commit/aac58ea8f641dffdb4419c91c1612f58c4aa95c1))
* **process:** add symlink manifest path guard coverage ([e7bf456](https://github.com/I-am-PUID-0/DUMB/commit/e7bf456f96ae77dbc1bc9263472a17023ade2e4f))
* **process:** add update notice helper coverage ([168c5cb](https://github.com/I-am-PUID-0/DUMB/commit/168c5cb7e2f6e59f67be43f9d7f373d57faff427))
* **security:** add CORS compatibility checks and hardening coverage ([637c61e](https://github.com/I-am-PUID-0/DUMB/commit/637c61ef270633d019ca4da135696cf5ed064893))


### 🎨 Styles

* **prowlarr:** format Whisparr custom indexer changes ([d249306](https://github.com/I-am-PUID-0/DUMB/commit/d249306324f02b16575cf7f0b1bae75a1ce668a2))

## [2.5.0](https://github.com/I-am-PUID-0/DUMB/compare/2.4.2...2.5.0) (2026-05-29)


### ✨ Features

* **api:** implement update notices management and version handling ([1440e8a](https://github.com/I-am-PUID-0/DUMB/commit/1440e8a84c48588721cfaf6c59968c741eb30a65))
* **proxy:** add TPA and Cloudflared optional services ([8eb474f](https://github.com/I-am-PUID-0/DUMB/commit/8eb474f94ed584fc577c59f4f104e38b64f600a5))
* **pulsarr:** add optional Pulsarr service ([eb19a19](https://github.com/I-am-PUID-0/DUMB/commit/eb19a195a0e9721e25666715b1c5dd7c94a4612a)), closes [#149](https://github.com/I-am-PUID-0/DUMB/issues/149)


### 🐛 Bug Fixes

* **decypharr:** prepare DFS cache dir before startup ([85ecde7](https://github.com/I-am-PUID-0/DUMB/commit/85ecde7379f2f9ae8a2e557b9a3ec33164230be8))
* **prowlarr:** sync custom indexers to Whisparr ([85ecde7](https://github.com/I-am-PUID-0/DUMB/commit/85ecde7379f2f9ae8a2e557b9a3ec33164230be8)), closes [#212](https://github.com/I-am-PUID-0/DUMB/issues/212)
* **rclone:** allow direct provider credentials ([a05c24f](https://github.com/I-am-PUID-0/DUMB/commit/a05c24f32283aa385e6f4a4ea750cf286e866d2c)), closes [#205](https://github.com/I-am-PUID-0/DUMB/issues/205)
* **setup:** persist pnpm store outside service dirs ([c5b31e2](https://github.com/I-am-PUID-0/DUMB/commit/c5b31e23baabedf3cc246d14ef20c26e39b397a9)), closes [#204](https://github.com/I-am-PUID-0/DUMB/issues/204)
* **tpa:** add ADMIN_COOKIE_SECURE option to configuration ([61524ac](https://github.com/I-am-PUID-0/DUMB/commit/61524ac32bd3ac97fdf7229af9257756b6c9d008))

## [2.4.2](https://github.com/I-am-PUID-0/DUMB/compare/2.4.1...2.4.2) (2026-05-26)


### 🐛 Bug Fixes

* **devcontainer:** update remote environment variables and post-start command ([1e6bde6](https://github.com/I-am-PUID-0/DUMB/commit/1e6bde63cb1bfbbd2cb75a166ac0f3f7cfd1eb47))
* **docker:** Dockerfile healthcheck and entrypoint commands ([#197](https://github.com/I-am-PUID-0/DUMB/issues/197)) ([f320ceb](https://github.com/I-am-PUID-0/DUMB/commit/f320ceb8e27c2ed9bf3d900411841c79f315c9a1))
* **Dockerfile:** correct PATH export syntax in .bashrc ([1e6bde6](https://github.com/I-am-PUID-0/DUMB/commit/1e6bde63cb1bfbbd2cb75a166ac0f3f7cfd1eb47))


### 🤡 Other Changes

* **deps:** update dependencies ([31fa019](https://github.com/I-am-PUID-0/DUMB/commit/31fa0190b0ea9a1ec3a492b00b166aff14a5737e))
* **deps:** update dependencies ([c58af4d](https://github.com/I-am-PUID-0/DUMB/commit/c58af4d1e0420df12e473389e6f912b693de7d1a))
* **deps:** update uvicorn to version 0.48.0 in dependencies ([e9960e1](https://github.com/I-am-PUID-0/DUMB/commit/e9960e146ef01004f7986b1b74b1298372872a06))
* **workflows:** upgrade docker/setup-buildx-action to v4.1.0 ([1e6bde6](https://github.com/I-am-PUID-0/DUMB/commit/1e6bde63cb1bfbbd2cb75a166ac0f3f7cfd1eb47))

## [2.4.1](https://github.com/I-am-PUID-0/DUMB/compare/2.4.0...2.4.1) (2026-04-16)


### 🐛 Bug Fixes

* **decypharr:** remove unused folder assignments and simplify debrid configuration logic ([bdd39c7](https://github.com/I-am-PUID-0/DUMB/commit/bdd39c7d86a1847e1b7afcc21c5816254a6ffc7d))


### 🤡 Other Changes

* **deps:** update dependencies ([dc63dc2](https://github.com/I-am-PUID-0/DUMB/commit/dc63dc28af1e6625b0135a73ce14f22174d44f77))

## [2.4.0](https://github.com/I-am-PUID-0/DUMB/compare/2.3.0...2.4.0) (2026-04-14)


### ✨ Features

* add new issue templates for bug reports, feature requests, and help requests ([95d12c9](https://github.com/I-am-PUID-0/DUMB/commit/95d12c9df4730c09f9ea4a66d9d7e2c517e0fa83))
* **api:** replace stacktrace sanitization with safe API response handling ([2fe6a5a](https://github.com/I-am-PUID-0/DUMB/commit/2fe6a5af4267a8ca911cefb60aa6722f3dc2e17f))
* **autoupdate, dotnet:** Enhance .NET application management ([4e45519](https://github.com/I-am-PUID-0/DUMB/commit/4e45519bd4ff616d2f880146d77448fe6d02fd19))
* **branch:** Improve automated branch updates and Decypharr build ([478c87d](https://github.com/I-am-PUID-0/DUMB/commit/478c87dd2f6ae966466f8763d8fe2737624418b4))
* **process:** Introduces `_effective_core_dependencies` ([b61e1b8](https://github.com/I-am-PUID-0/DUMB/commit/b61e1b8819e00c173e6ed09a868a1e8915b03cc9))
* rename huntarr to neutarr and update related configurations ([dbbd217](https://github.com/I-am-PUID-0/DUMB/commit/dbbd217668a1f71d5eb65557e59c3e5b3e9a2ae8))
* **riven_settings:** Adds Debrid Link support ([b61e1b8](https://github.com/I-am-PUID-0/DUMB/commit/b61e1b8819e00c173e6ed09a868a1e8915b03cc9))
* **security:** add security policy document with reporting guidelines ([3d9857d](https://github.com/I-am-PUID-0/DUMB/commit/3d9857dd97cf78bcd58b1e7a36f934f35ae38be8))
* **security:** bolster security and refine path handling ([3b38abb](https://github.com/I-am-PUID-0/DUMB/commit/3b38abb27f68b2140ab5cf2682e426611f7e52b9))
* **security:** Sanitize sensitive configuration credentials ([0c1a19b](https://github.com/I-am-PUID-0/DUMB/commit/0c1a19b29d6df468f1533d2f34ab45e5e7be8c54))
* **setup:** add pip bootstrap functionality for Python virtual environments ([385f406](https://github.com/I-am-PUID-0/DUMB/commit/385f4060319892e91482435d19c5e7a30ccb6589))
* **setup:** Adds FUSE config and runtime dependencies ([b61e1b8](https://github.com/I-am-PUID-0/DUMB/commit/b61e1b8819e00c173e6ed09a868a1e8915b03cc9))
* **setup:** Improves Riven Backend branch install logic ([b61e1b8](https://github.com/I-am-PUID-0/DUMB/commit/b61e1b8819e00c173e6ed09a868a1e8915b03cc9))
* **stacktrace:** add stacktrace sanitization to improve error handling ([a599836](https://github.com/I-am-PUID-0/DUMB/commit/a599836bf7d4883e5aa2c560460d683f4db047a5))
* update Python environment setup to include Python 3.12 and related packages ([0907305](https://github.com/I-am-PUID-0/DUMB/commit/0907305ec3068f0d97de33ec7d10b4f483d842ee))
* **user_management:** add debrid mount directory creation and ownership management ([839b153](https://github.com/I-am-PUID-0/DUMB/commit/839b153a48736ac4fcc798574ff777705a18e6ec))


### 🐛 Bug Fixes

* **api:** simplify exception handling in process fetching functions ([3d114f9](https://github.com/I-am-PUID-0/DUMB/commit/3d114f9661a6536ba5953316d50364183b806f03))
* **decypharr:** adjust rclone startup sequence to prevent deadlock and ensure proper dependency handling ([a3abebc](https://github.com/I-am-PUID-0/DUMB/commit/a3abebc677da04ff916bb28019261eae6aecd702))
* **decypharr:** enhance API key management and streamline external rclone integration during startup ([428f86d](https://github.com/I-am-PUID-0/DUMB/commit/428f86ddef0f00cea4a3f85c68231c92a19de585))
* **decypharr:** reconcile mount config and managed rclone across external_rclone/dfs modes ([457aca1](https://github.com/I-am-PUID-0/DUMB/commit/457aca152b3afa6fa5122ed499ea7832d499ce3e))
* **decypharr:** simplify mount type logic and remove beta branch handling in startup process ([a01f444](https://github.com/I-am-PUID-0/DUMB/commit/a01f44481a73b6ee2591eebf87fd5e2df2bdbea3))
* **neutarr:** add target_instance_name parameter to setup_neutarr function ([08ba827](https://github.com/I-am-PUID-0/DUMB/commit/08ba827dbdc72a6a45f483513c8a330ee41e1744))
* **nzbdav:** handle empty NzbDAV version in environment variable ([5370c78](https://github.com/I-am-PUID-0/DUMB/commit/5370c786e6dfdc585f776991afa050e01b4c1f3d))
* preserve file permissions in _atomic_write ([3aa2c33](https://github.com/I-am-PUID-0/DUMB/commit/3aa2c338c6cbe1ba295042d8ed321c47ed6e277e))
* **process:** Fixes dependency retrieval ([b61e1b8](https://github.com/I-am-PUID-0/DUMB/commit/b61e1b8819e00c173e6ed09a868a1e8915b03cc9))
* **symlink:** update path handling for symlink backups and manifests ([c6f1c66](https://github.com/I-am-PUID-0/DUMB/commit/c6f1c662d08e3535904f224b6365d1a260abe6d5))
* use atomic writes for dumb_config.json to prevent corruption ([fb68742](https://github.com/I-am-PUID-0/DUMB/commit/fb68742ea48d702192d6e889b2f3cecacd9db144)), closes [#132](https://github.com/I-am-PUID-0/DUMB/issues/132)
* **versions:** Improves version comparison logic ([1a33b87](https://github.com/I-am-PUID-0/DUMB/commit/1a33b876b1e19529bdd6b89d90760de815607d0a))
* **versions:** simplify exception messages in version reading functions ([3157d61](https://github.com/I-am-PUID-0/DUMB/commit/3157d61e609a9cc7a7feae34b97d0e572220e3d0))
* widen inner except to OSError in _atomic_write ([59d662c](https://github.com/I-am-PUID-0/DUMB/commit/59d662c0b983d0c095483b7fdf41e47bb1fc520b))


### 🤡 Other Changes

* **ci:** add Code of Conduct and Pull Request Template ([5eeda79](https://github.com/I-am-PUID-0/DUMB/commit/5eeda79471ac76108d7757c76a74226885bff0b7))
* **deps:** update dependencies ([44fc511](https://github.com/I-am-PUID-0/DUMB/commit/44fc51129429645a882a448743107a0a48604e82))
* **deps:** update dependencies ([04c0788](https://github.com/I-am-PUID-0/DUMB/commit/04c078896bbfe76889af864ebd0453a2eb7e8bb3))
* **deps:** updates core dependencies ([32fdc67](https://github.com/I-am-PUID-0/DUMB/commit/32fdc67886c2d2115b4fdb60529a33dd4795e4e0))
* **docs:** update readme ([19e3689](https://github.com/I-am-PUID-0/DUMB/commit/19e36894594dec5d6b8fc64d8f9e3c2558ff067a))
* **docs:** update readme ([398fc87](https://github.com/I-am-PUID-0/DUMB/commit/398fc87c89124b764d069d02a6bbe97bcd9db06e))
* update dependencies and devcontainer setup ([9affefd](https://github.com/I-am-PUID-0/DUMB/commit/9affefd91537f38e1efe0998acf2be509921c5b2))


### 📖 Documentation

* add contributing guidelines for the project ([cc4414b](https://github.com/I-am-PUID-0/DUMB/commit/cc4414bc733611c48a60258a014316e83b9e76dc))


### 🚀 CI/CD Pipeline

* **dev:** configure automated workflows for the dev branch ([9ecf9f7](https://github.com/I-am-PUID-0/DUMB/commit/9ecf9f71adf23a44db0731d55f77560a1e19b989))


### 🛠️ Build System

* **deps-dev:** bump black from 26.1.0 to 26.3.1 ([#155](https://github.com/I-am-PUID-0/DUMB/issues/155)) ([c9919d4](https://github.com/I-am-PUID-0/DUMB/commit/c9919d465ed55788018f1cc0fb5c1982423bf931))
* **deps:** bump docker/build-push-action from 6.19.2 to 7.0.0 ([#150](https://github.com/I-am-PUID-0/DUMB/issues/150)) ([65748f7](https://github.com/I-am-PUID-0/DUMB/commit/65748f78e6a8c9bae0e4a2ab8360b3b8b2a05ad7))
* **deps:** bump docker/setup-buildx-action from 3.12.0 to 4.0.0 ([6ceef54](https://github.com/I-am-PUID-0/DUMB/commit/6ceef54438c95986b7b2544057d0de3ef0b5ab94))
* **deps:** bump pyjwt from 2.11.0 to 2.12.0 ([#158](https://github.com/I-am-PUID-0/DUMB/issues/158)) ([8b4a7a9](https://github.com/I-am-PUID-0/DUMB/commit/8b4a7a9ec9dd48b965ebf816157d6dea90fb973e))
* **deps:** update CI actions and dependencies ([0e3ec3b](https://github.com/I-am-PUID-0/DUMB/commit/0e3ec3b27878b13d188e89e95ed989606d2e264f))

## [2.3.0](https://github.com/I-am-PUID-0/DUMB/compare/2.2.1...2.3.0) (2026-02-13)


### ✨ Features

* **config:** Implements deep merge for config updates ([4a39f2e](https://github.com/I-am-PUID-0/DUMB/commit/4a39f2e2c25ebca2db5e365a5eb04e9531357eb7))

## [2.2.1](https://github.com/I-am-PUID-0/DUMB/compare/2.2.0...2.2.1) (2026-02-13)


### 🐛 Bug Fixes

* **dev:** Upgrades cffi and cryptography to ensure a working crypto stack. ([4bcf962](https://github.com/I-am-PUID-0/DUMB/commit/4bcf96285ddf45a0f2e00aac18005baa56359de7))
* **prowlarr:** Preserves user-defined tags in Prowlarr application settings while ensuring managed tags are present. This prevents the system from removing tags manually added by the user. ([4bcf962](https://github.com/I-am-PUID-0/DUMB/commit/4bcf96285ddf45a0f2e00aac18005baa56359de7))


### 🤡 Other Changes

* **deps:** update fastapi and platformdirs versions to 0.129.0 and 4.7.0 respectively ([b259a48](https://github.com/I-am-PUID-0/DUMB/commit/b259a48cf1ad840adfa6b9434a504b3cfe4415e0))
* **deps:** update packaging and websockets version constraints in pyproject.toml ([e9c95f0](https://github.com/I-am-PUID-0/DUMB/commit/e9c95f08ae98327a006f889bafe34d2a287668ec))

## [2.2.0](https://github.com/I-am-PUID-0/DUMB/compare/2.1.0...2.2.0) (2026-02-12)


### ✨ Features

* adds frontend build fingerprinting to Decypharr ([d5d923f](https://github.com/I-am-PUID-0/DUMB/commit/d5d923f9f4633ae67f1a54a42c610c53cc9b1563))
* **api:** adds a new endpoint for visualizing service dependencies ([dcc4ab9](https://github.com/I-am-PUID-0/DUMB/commit/dcc4ab93c57970f729b95be569715c026703d6de))
* **auto-update:** Introduce auto-update start time ([b9133a5](https://github.com/I-am-PUID-0/DUMB/commit/b9133a54f8d5749f8734cc92c96b1cc15faa5d64))
* **decypharr:** Introduces mount type selection and DFS support ([f18886b](https://github.com/I-am-PUID-0/DUMB/commit/f18886b6da8b47079e64e323cae70c91086feb8f))
* **dependency_graph:** Implements conditional dependency mapping ([f32e35a](https://github.com/I-am-PUID-0/DUMB/commit/f32e35a54c5cf352f7f6328ed41aae20c9e7a6d7))
* **geek mode:** expands geek mode and process start time ([9910c8e](https://github.com/I-am-PUID-0/DUMB/commit/9910c8edbc2dfb6c4301bfb6c862d49f675ba635))
* **profilarr:** adds core_service support for Profilarr ([d05eb20](https://github.com/I-am-PUID-0/DUMB/commit/d05eb204c9f82a7553100defdb42e7696a89e556))
* **profilarr:** adds Profilarr service ([99b91a6](https://github.com/I-am-PUID-0/DUMB/commit/99b91a6ba10887fde3d4cf1ebcbe3f0f0b60df40))
* **symlinks:** adds symlink manifest management endpoints and enhances the symlink utility ([644a67b](https://github.com/I-am-PUID-0/DUMB/commit/644a67bd3d6da823cfd0890459d344907583fde9))
* **symlinks:** adds symlink manifest preview endpoint ([451e04e](https://github.com/I-am-PUID-0/DUMB/commit/451e04ee3a8ab3ddb244ac27f4d734d770b35cf9))
* **symlinks:** alpha (do not use yet) implementation of scheduled symlink backups and repair endpoints ([4656a40](https://github.com/I-am-PUID-0/DUMB/commit/4656a404abac239a8dd5050e35d480f49bce5df6))
* **symlinks:** Implements asynchronous symlink repair endpoint ([3f09aea](https://github.com/I-am-PUID-0/DUMB/commit/3f09aea7608f123bec3b6b1af5652677348aada6))
* **ui:** adds sidebar config options ([73b7f9e](https://github.com/I-am-PUID-0/DUMB/commit/73b7f9e637c573c39ba6fefdff00aa7695a81a4e))


### 🐛 Bug Fixes

* **decypharr:** consolidate Decypharr mount path logic and prioritize explicit configuration. ([c3ec1ab](https://github.com/I-am-PUID-0/DUMB/commit/c3ec1ab87bca323def44af4d5afd73d728a2b5b6))
* **decypharr:** enhance mount path handling in configuration for beta consolidated mounts ([ea9ee13](https://github.com/I-am-PUID-0/DUMB/commit/ea9ee13381b58d080206c562f3d831f638fa8f4f))
* **process:** prevent duplicate setup during service restart by delegating to updater ([b6a73c3](https://github.com/I-am-PUID-0/DUMB/commit/b6a73c3c4296d480cab01138b41314ed968b8e92))


### 🤡 Other Changes

* **deps:** updates poetry.lock with the latest dependency versions ([1f33a87](https://github.com/I-am-PUID-0/DUMB/commit/1f33a879e58e012ed5b2af2c01b9ae0a3d93b74a))

## [2.1.0](https://github.com/I-am-PUID-0/DUMB/compare/2.0.0...2.1.0) (2026-02-04)


### ✨ Features

* **announce-dev:** add Discord announcement for dev branch updates ([fb6e3c0](https://github.com/I-am-PUID-0/DUMB/commit/fb6e3c066ac56120249687068d541eecaebd26bb))
* **arrs:** enable GitHub releases for Arr services ([8e720f5](https://github.com/I-am-PUID-0/DUMB/commit/8e720f56440764588ccc6772206ded65b28386f4))
* **auto_update:** Adds manual update functionality ([fd58a71](https://github.com/I-am-PUID-0/DUMB/commit/fd58a71696b038361793a1b4249b8f213d467ded))
* **auto-update:** add force update check option to auto_update method ([fbfce8f](https://github.com/I-am-PUID-0/DUMB/commit/fbfce8fa75ed6716cabcaf15882538ed7e6d0c4f))
* **connection_manager:** initialize event loop if closed during websocket connection ([16a8879](https://github.com/I-am-PUID-0/DUMB/commit/16a88795e2bae492cd1d87e7faff335285f9f79d))
* **connection_manager:** initialize event loop if closed during websocket connection ([71ff724](https://github.com/I-am-PUID-0/DUMB/commit/71ff7244f4d6f433da5ba065b944989bfc2071d9))
* **dev:** Implements dev branch versioning and tagging ([9fddaa2](https://github.com/I-am-PUID-0/DUMB/commit/9fddaa248d1f92a94a72971c55bf6192865ad199))
* Enhances commit message with links to GitHub ([1d4467a](https://github.com/I-am-PUID-0/DUMB/commit/1d4467aefd3db669ea3c3ac2faec12feffc1bb75))
* **process:** add seerr_sync capability to capabilities response ([cbb2c0e](https://github.com/I-am-PUID-0/DUMB/commit/cbb2c0e76317eac273ab79b07deb5a2867b5486f))
* **seerr_sync:** adds Seerr sync service ([c525a1b](https://github.com/I-am-PUID-0/DUMB/commit/c525a1b04112f24a983470dd32d2a8f7c01c1369))
* **seerr_sync:** adds Seerr sync test endpoint ([059c884](https://github.com/I-am-PUID-0/DUMB/commit/059c884c0494bb42cb1d9fd27522212941f3d5dc))
* **setup:** create backup directory and patch backup_routes.py for Huntarr ([fbfce8f](https://github.com/I-am-PUID-0/DUMB/commit/fbfce8fa75ed6716cabcaf15882538ed7e6d0c4f))


### 🐛 Bug Fixes

* **clid:** sets the CLI debrid and battery ports to their correct config values. ([fb6db21](https://github.com/I-am-PUID-0/DUMB/commit/fb6db2157a58168fd88daf96043742f2c08bc960))
* **dependencies:** remove websocket close calls on authentication errors ([16a8879](https://github.com/I-am-PUID-0/DUMB/commit/16a88795e2bae492cd1d87e7faff335285f9f79d))
* **dependencies:** remove websocket close calls on authentication errors ([71ff724](https://github.com/I-am-PUID-0/DUMB/commit/71ff7244f4d6f433da5ba065b944989bfc2071d9))
* **logger:** streamline websocket logging with existing event loop ([16a8879](https://github.com/I-am-PUID-0/DUMB/commit/16a88795e2bae492cd1d87e7faff335285f9f79d))
* **logger:** streamline websocket logging with existing event loop ([71ff724](https://github.com/I-am-PUID-0/DUMB/commit/71ff7244f4d6f433da5ba065b944989bfc2071d9))
* **processes:** treat quick success exits as non-errors ([b87c788](https://github.com/I-am-PUID-0/DUMB/commit/b87c78821ebf6c5c6eb2ebefaf96000ddd0b0dfa))
* **setup:** save configuration after project setup for dumb frontend ([aa26910](https://github.com/I-am-PUID-0/DUMB/commit/aa269108bad976b542097075221a7e26c85814e2))
* **traefik:** disable version check in global configuration ([68f2a3b](https://github.com/I-am-PUID-0/DUMB/commit/68f2a3bf8816ed39f668643777efd9762ace094c))
* **zilean:** updates Zilean base URL handling and configuration ([b2dd794](https://github.com/I-am-PUID-0/DUMB/commit/b2dd794c28729fc8b0b652343e2a738b540b007b))


### 🤡 Other Changes

* **announce-dev:** update announcement message to use a wrench emoji for dev branch updates ([8727a60](https://github.com/I-am-PUID-0/DUMB/commit/8727a60f1f7f4ff59f9405a13f980f7848a86035))
* **deps:** updates dependencies ([8ae9383](https://github.com/I-am-PUID-0/DUMB/commit/8ae9383662c127740e10afe38f293a13a7eadd83))
* **docs:** update documentation links for NzbDAV, Seerr, and Huntarr services ([19b0a51](https://github.com/I-am-PUID-0/DUMB/commit/19b0a5164445976c498330cabcafc1f012d1fd89))
* **docs:** update documentation links to point to new domain ([1901698](https://github.com/I-am-PUID-0/DUMB/commit/19016986bc97d4cce1b9939a391e3d2c2e2449db))


### 🛠️ Refactors

* **nzbdav:** use backend port for rclone WebDAV mount ([c275c71](https://github.com/I-am-PUID-0/DUMB/commit/c275c7118267892244c46780a80384b102ae3b23))

## [2.0.0](https://github.com/I-am-PUID-0/DUMB/compare/1.7.0...2.0.0) (2026-01-26)


### ⚠ BREAKING CHANGES

* **docker-image:** remove riven frontend and backend builder stages from Dockerfile

### ✨ Features

* add in-process ffprobe monitor for Sonarr/Radarr hangs ([0ff51a8](https://github.com/I-am-PUID-0/DUMB/commit/0ff51a850b54dac1b2f4dfd8044fde2497c303af))
* **api process:** add capabilities endpoint to retrieve optional service options ([aab889d](https://github.com/I-am-PUID-0/DUMB/commit/aab889d847cac45d9afa0464fa8a16b529dfefb7))
* **api process:** add support for optional service configurations in UnifiedStartRequest ([6c0308c](https://github.com/I-am-PUID-0/DUMB/commit/6c0308c7fa2dac33459633e5dde0a536bc7ee9b5))
* **api:** add size attribute to log file response ([7696c22](https://github.com/I-am-PUID-0/DUMB/commit/7696c22836c7a3c4aaeaceba1abd7d42318b0546))
* **arr:** implement pinned version support and update logic for ArrInstaller ([f60c1bd](https://github.com/I-am-PUID-0/DUMB/commit/f60c1bda1fa5605dc185e6677af1983b0f201cfb))
* **auth:** implement JWT authentication with user management ([7596137](https://github.com/I-am-PUID-0/DUMB/commit/75961373b2ad405f046be0d78a20f95f1607927b))
* **auto_update:** add support for Jellyfin and Emby updates with pinned versions ([f60c1bd](https://github.com/I-am-PUID-0/DUMB/commit/f60c1bda1fa5605dc185e6677af1983b0f201cfb))
* **auto-restart:** implement auto-restart configuration and monitoring for processes ([a40e8e7](https://github.com/I-am-PUID-0/DUMB/commit/a40e8e7fabe5f7260020c174a0fa08344fcb432e)), closes [#57](https://github.com/I-am-PUID-0/DUMB/issues/57)
* **auto-update:** enhance initial update check and preinstall handling ([39ab554](https://github.com/I-am-PUID-0/DUMB/commit/39ab5549def996da872f3d1b220f2782afdec3d9))
* **config:** add support for INI configuration file parsing and writing ([50d8b2d](https://github.com/I-am-PUID-0/DUMB/commit/50d8b2de42befa085cb6703cdea1f31d6e18ddb3))
* **config:** add UI log timestamp configuration options ([0c86aec](https://github.com/I-am-PUID-0/DUMB/commit/0c86aec19145a8b3858a5a20e6df423835806878))
* **core-services:** add Zilean sponsorship URL and enhance core service handling in wait entries ([6ba1299](https://github.com/I-am-PUID-0/DUMB/commit/6ba12994129f20aeeeaf43a38cc63e7d69208d09))
* **core-services:** support multi-core arr instances and conditional combined roots ([27cea3d](https://github.com/I-am-PUID-0/DUMB/commit/27cea3ddf0cc6c0c45edd487c4aaa8d60e5960a5))
* **dbrepair:** implement Plex DBRepair functionality and configuration ([6ca1f67](https://github.com/I-am-PUID-0/DUMB/commit/6ca1f672788d5d37fe52582761f41ca8f67d484e)), closes [#97](https://github.com/I-am-PUID-0/DUMB/issues/97)
* **emby:** add Emby Media Server port configuration ([ad2340e](https://github.com/I-am-PUID-0/DUMB/commit/ad2340e9fb90e3bd47380d9f92ccbd3a71d5a929))
* **emby:** add use_system_ffmpeg option and relink binaries ([7f35c9e](https://github.com/I-am-PUID-0/DUMB/commit/7f35c9e017f68c4113663dd4ebcda8e2cf8e9f31))
* **healthcheck:** adds process port verification ([7be53a0](https://github.com/I-am-PUID-0/DUMB/commit/7be53a08ce7f718d9524bb96a164907e02e50681))
* **jellyfin:** add Jellyfin Media Server port configuration ([ad2340e](https://github.com/I-am-PUID-0/DUMB/commit/ad2340e9fb90e3bd47380d9f92ccbd3a71d5a929))
* **logger:** Adds subprocess logging to files ([51de776](https://github.com/I-am-PUID-0/DUMB/commit/51de776f02fc67fff99b578b5faa3f3f1916d5aa))
* **logging:** add log file configuration for various services and implement access logging ([80f466c](https://github.com/I-am-PUID-0/DUMB/commit/80f466cc4d0ccaf0c8b88cd9c390acefa4f4a397))
* **logging:** keep file logging when suppressing console/websocket ([218fa2c](https://github.com/I-am-PUID-0/DUMB/commit/218fa2cd63d5eca09009289f7d4fd249a8d374e8))
* **logs:** add Traefik log file discovery ([ad2340e](https://github.com/I-am-PUID-0/DUMB/commit/ad2340e9fb90e3bd47380d9f92ccbd3a71d5a929))
* **metrics:** add history series endpoint and enhance metrics collection ([6f78400](https://github.com/I-am-PUID-0/DUMB/commit/6f7840033e13ea9199ff9db76372e19a8788d3ca))
* **metrics:** add process connections collection to MetricsCollector ([629a853](https://github.com/I-am-PUID-0/DUMB/commit/629a8535815545119e48146180fc54154a10de6e))
* **metrics:** Extends metrics history management ([01bd593](https://github.com/I-am-PUID-0/DUMB/commit/01bd593356ded720d8fb82de1a2d7a7c768649f8))
* **metrics:** implement metrics collection and history tracking ([dff26de](https://github.com/I-am-PUID-0/DUMB/commit/dff26de5066036375009edd8ea105b3aa53971e5))
* **nzbdav:** add core service support, config, and setup flow ([20b9595](https://github.com/I-am-PUID-0/DUMB/commit/20b9595add59a2da0bc2469888b1fa13060452c8))
* **plex:** add installation logic for Plex Media Server if not found during auto_update ([6364281](https://github.com/I-am-PUID-0/DUMB/commit/6364281b0bc73dc35212d73a050bd53332e6c96f))
* **plex:** add support for pinned version in Plex installation and update checks ([cf29b7e](https://github.com/I-am-PUID-0/DUMB/commit/cf29b7e657c4742bf3c6db57b29d43f7fa96be73)), closes [#15](https://github.com/I-am-PUID-0/DUMB/issues/15)
* **port-management:** implement comprehensive port availability checking ([ad2340e](https://github.com/I-am-PUID-0/DUMB/commit/ad2340e9fb90e3bd47380d9f92ccbd3a71d5a929))
* **port-management:** implement global port reservation and configuration handling for NzbDAV ([827f1c8](https://github.com/I-am-PUID-0/DUMB/commit/827f1c83794b8ed8a8147aee37dd7f457d6456c4))
* **processes:** prioritize stopping media servers before other processes ([2fdc98b](https://github.com/I-am-PUID-0/DUMB/commit/2fdc98b0b7e457ffd7cd750cb850eb618c7c0081))
* **prowlarr:** auto-sync Arr applications on service lifecycle ([20b9595](https://github.com/I-am-PUID-0/DUMB/commit/20b9595add59a2da0bc2469888b1fa13060452c8))
* **seerr:** add Seerr support and configuration options ([336cbec](https://github.com/I-am-PUID-0/DUMB/commit/336cbece18145c655c4049055c78a694879fb1b6))
* **service-ui:** add endpoint to retrieve service UI mapping ([a52f4c6](https://github.com/I-am-PUID-0/DUMB/commit/a52f4c664e6d93e86470fcba0f233d39ab2e57f9))
* **setup:** add riven bootstrap and plexapi dependency management to patch riven backend v0.23.6 pinned dep issue ([2bd5fd1](https://github.com/I-am-PUID-0/DUMB/commit/2bd5fd16eefa2664d57639da07ffbda3081ee735))
* **setup:** Adds rclone unmount to decypharr ([5b4114f](https://github.com/I-am-PUID-0/DUMB/commit/5b4114fbc517385fb94240db8f92d7795a63da9c))
* **setup:** implement project setup with preinstall support and locking mechanism ([8c62590](https://github.com/I-am-PUID-0/DUMB/commit/8c625908bbb47cffe5d6717432167ab108cfb23f))
* **startup:** add dependency-aware orchestration and Huntarr support ([b04b9cf](https://github.com/I-am-PUID-0/DUMB/commit/b04b9cfe37513081b979769e3760ed525ad4e9de))
* **startup:** add dependency-aware parallel startup and shutdown-safe waits ([a382f60](https://github.com/I-am-PUID-0/DUMB/commit/a382f60fad1bb01c53c44cecc1796aaa9cc6e167))
* **status:** add websocket status endpoint and improve process health checks ([02a4d60](https://github.com/I-am-PUID-0/DUMB/commit/02a4d60279f9c9077c1ebfa155ad2918eb765f30))
* **tautulli:** add Tautulli support and configuration options ([2d61f27](https://github.com/I-am-PUID-0/DUMB/commit/2d61f270a29dee92cdd0ea4a27b6ad4d95767f44)), closes [#16](https://github.com/I-am-PUID-0/DUMB/issues/16)
* **traefik:** add Traefik reverse proxy integration for service UIs ([ad2340e](https://github.com/I-am-PUID-0/DUMB/commit/ad2340e9fb90e3bd47380d9f92ccbd3a71d5a929))
* **traefik:** enhance service name sanitization for URL safety ([daa2dda](https://github.com/I-am-PUID-0/DUMB/commit/daa2dda76ada20c3931807bcdb641c2d39d722e6))


### 🐛 Bug Fixes

* **api:** correct OpenAPI URL reference in Scalar docs ([ad2340e](https://github.com/I-am-PUID-0/DUMB/commit/ad2340e9fb90e3bd47380d9f92ccbd3a71d5a929))
* **arr:** add force option to install method to skip installation if binary exists ([f613120](https://github.com/I-am-PUID-0/DUMB/commit/f6131208b4c2a8b191490dcd99aacd1a59ac5366))
* **arr:** improve error handling and extraction process in install method ([647c3d5](https://github.com/I-am-PUID-0/DUMB/commit/647c3d5018bfb28835fa243d4857ddcc2a1b0467))
* **cli_debrid:** chown utilities on startup and during setup ([420eefb](https://github.com/I-am-PUID-0/DUMB/commit/420eefb516dc92453b2a99b4150faff117b3b889))
* **config:** enhance XML config handling in save_config_file and write_rclone_config functions ([90a4554](https://github.com/I-am-PUID-0/DUMB/commit/90a4554e9fceb23ceba58e7b95018d003fe0f01a))
* **config:** improves arr, decypharr, and nzbdav configuration handling ([2ad20b0](https://github.com/I-am-PUID-0/DUMB/commit/2ad20b0c9a78df250426fa1e1f43f17745735914))
* **dbrepair:** defer first scheduled run by configured interval and log next run time ([7579908](https://github.com/I-am-PUID-0/DUMB/commit/7579908b2e550b35898fe2faf42244d16106a359))
* **decypharr:** update arrs handling in patch_decypharr_config to use desired_arrs - avoiding external arrs ([2a65e2d](https://github.com/I-am-PUID-0/DUMB/commit/2a65e2dcebaee496cef6b251d3788950040e9650))
* **deps:** update psutil to version 7.2.0 and adjust dependencies ([c43b45b](https://github.com/I-am-PUID-0/DUMB/commit/c43b45b63eb99f33c5e6e783e13bc37af31b8653))
* **devcontainer:** change default terminal profile to bash and update postCreateCommand for poetry installation ([5ea1521](https://github.com/I-am-PUID-0/DUMB/commit/5ea1521b90f41efbff4741182808e0cd1e38f759))
* **docker:** update dependencies in Dockerfile for improved compatibility ([d05a990](https://github.com/I-am-PUID-0/DUMB/commit/d05a990662cc898e5135b2833d7804882369aa0d)), closes [#98](https://github.com/I-am-PUID-0/DUMB/issues/98)
* **jellyfin:** allow installation of specific Jellyfin versions ([f60c1bd](https://github.com/I-am-PUID-0/DUMB/commit/f60c1bda1fa5605dc185e6677af1983b0f201cfb))
* **main:** start media server(s) after other services ([9a858a4](https://github.com/I-am-PUID-0/DUMB/commit/9a858a47f9426614a5ec0643a2134539043fe84c))
* **nzbdav:** add chown_single call for parent directory in ensure_symlink_roots ([8db318b](https://github.com/I-am-PUID-0/DUMB/commit/8db318baa4265c045f512e81d5b3d756181d5c60))
* **nzbdav:** enhance chown_single logic with error handling and logging ([629a853](https://github.com/I-am-PUID-0/DUMB/commit/629a8535815545119e48146180fc54154a10de6e))
* **poetry.lock:** update ruamel.yaml version to 0.18.17 and adjust python version constraints ([5ea1521](https://github.com/I-am-PUID-0/DUMB/commit/5ea1521b90f41efbff4741182808e0cd1e38f759))
* **processes:** improve error handling during process startup and logging ([cd544b1](https://github.com/I-am-PUID-0/DUMB/commit/cd544b1a58ab4e85e7bb5f6d8579d14c83d5ea03))
* **processes:** update core_service description for clarity ([fdda589](https://github.com/I-am-PUID-0/DUMB/commit/fdda58958372b8f18cb549eac0d3bdcf2d11fb12))
* **processes:** update stdout and stderr handling in start_process method for suppress_logging ([3bd3777](https://github.com/I-am-PUID-0/DUMB/commit/3bd37770eabb0b27c8ac20aff95a44610374a77b))
* **rclone:** add default flags to rclone setup for missing parsed flags ([395557e](https://github.com/I-am-PUID-0/DUMB/commit/395557e8521502521112d9b1cd98009789fe9601))
* **setup:** conditionally change ownership of Plex config directory ([9a858a4](https://github.com/I-am-PUID-0/DUMB/commit/9a858a47f9426614a5ec0643a2134539043fe84c))
* **setup:** enhance version handling logic for release and branch setups ([0818bf0](https://github.com/I-am-PUID-0/DUMB/commit/0818bf034d977ef8ace78f9ea243aaf5ce515280)), closes [#101](https://github.com/I-am-PUID-0/DUMB/issues/101)


### 🤡 Other Changes

* **config:** add pinned_version field to configuration files and schema ([f60c1bd](https://github.com/I-am-PUID-0/DUMB/commit/f60c1bda1fa5605dc185e6677af1983b0f201cfb))
* **config:** update Plex DBRepair default interval to weekly ([ad2340e](https://github.com/I-am-PUID-0/DUMB/commit/ad2340e9fb90e3bd47380d9f92ccbd3a71d5a929))
* **deps:** update fastapi to version 0.127.0 and uvicorn to version 0.40.0 ([d05e2ed](https://github.com/I-am-PUID-0/DUMB/commit/d05e2ed61c6bf2ffa86f08ed7cae9e65ed1ddac7))
* **nzbdav:** update service description ([ad2340e](https://github.com/I-am-PUID-0/DUMB/commit/ad2340e9fb90e3bd47380d9f92ccbd3a71d5a929))


### 🛠️ Refactors

* **docker-image:** comment out riven-backend-builder job and update dependencies in digest builds ([0750a71](https://github.com/I-am-PUID-0/DUMB/commit/0750a71528addbc7dd5e2abdea2319942edad454))
* **docker-image:** remove riven frontend and backend builder stages from Dockerfile ([bfbbb7d](https://github.com/I-am-PUID-0/DUMB/commit/bfbbb7d256b54d11779fc420c54a45eca7418611))
* **Dockerfile:** comment out riven-backend-builder stage for future review ([503a739](https://github.com/I-am-PUID-0/DUMB/commit/503a73943304f689a9690d9e024a57a40ff4ad2c))
* **setup.py:** remove unused import of 'key' from tomlkit ([5ea1521](https://github.com/I-am-PUID-0/DUMB/commit/5ea1521b90f41efbff4741182808e0cd1e38f759))
* **setup:** harden environment and rclone setup ([20b9595](https://github.com/I-am-PUID-0/DUMB/commit/20b9595add59a2da0bc2469888b1fa13060452c8)), closes [#56](https://github.com/I-am-PUID-0/DUMB/issues/56)
* **startup:** split install/config phases; add arr per-instance installs for pinned versions ([0080e29](https://github.com/I-am-PUID-0/DUMB/commit/0080e29263e1a2ee49c1644b1246855d7cf115fb))


### 🛠️ Build System

* **deps:** Updates dependencies ([75a47cf](https://github.com/I-am-PUID-0/DUMB/commit/75a47cfebc111a24852a2f28ec52ac2525c23c74))

## [1.7.0](https://github.com/I-am-PUID-0/DUMB/compare/1.6.0...1.7.0) (2025-12-18)


### ✨ Features

* **api:** add config schema endpoints ([30065fb](https://github.com/I-am-PUID-0/DUMB/commit/30065fb89299e674d308e5f524ffdae5111b799d))
* **api:** add sponsorship urls for processes ([99373fc](https://github.com/I-am-PUID-0/DUMB/commit/99373fc847311f487b6c346085f2510bfe534bf2))
* **api:** adds cursor-based pagination for logs endpoint ([3339e66](https://github.com/I-am-PUID-0/DUMB/commit/3339e66d111ebb795af35be829ad22e8b0da0874))
* **api:** enhances the start-core-service endpoint to support instance based core services ([99373fc](https://github.com/I-am-PUID-0/DUMB/commit/99373fc847311f487b6c346085f2510bfe534bf2))
* **config:** add logic to prune extraneous keys from config files during updates ([fdc063d](https://github.com/I-am-PUID-0/DUMB/commit/fdc063dfbef746e85df45e706fc637cc5d58865c))
* **core:** Add Jellyfin media server support ([e055a10](https://github.com/I-am-PUID-0/DUMB/commit/e055a10b23a78f8efcef214c447b2671d32f5b53)), closes [#13](https://github.com/I-am-PUID-0/DUMB/issues/13)
* **core:** add support for multi-instance debrid ([fdc063d](https://github.com/I-am-PUID-0/DUMB/commit/fdc063dfbef746e85df45e706fc637cc5d58865c))
* **core:** adds Emby, Sonarr, Radarr, Lidarr, Prowlarr, and Whisparr support ([99373fc](https://github.com/I-am-PUID-0/DUMB/commit/99373fc847311f487b6c346085f2510bfe534bf2))
* **decipher:** Improve Decypharr config ([8211f7f](https://github.com/I-am-PUID-0/DUMB/commit/8211f7f49d644f1bc3f7e38382997a7295df0461))
* **decypharr:** adds support for decypharr rclone mounts ([99373fc](https://github.com/I-am-PUID-0/DUMB/commit/99373fc847311f487b6c346085f2510bfe534bf2))
* **decypharr:** enhance Decypharr configuration ([f404d33](https://github.com/I-am-PUID-0/DUMB/commit/f404d335ae57acdbffb6d30aa2833ab5c8fb3dc4))
* **decypharr:** enhance Decypharr setup ([bb074fb](https://github.com/I-am-PUID-0/DUMB/commit/bb074fbbc163524f740e0f5d2edd6e4a3331b78b))
* **download:** add support for deb packages ([99373fc](https://github.com/I-am-PUID-0/DUMB/commit/99373fc847311f487b6c346085f2510bfe534bf2))


### 🐛 Bug Fixes

* **arrs:** Updates InstanceName in arr config ([f427cfd](https://github.com/I-am-PUID-0/DUMB/commit/f427cfd1bd9da559a422050edff5b56e0f6b74de))
* **ci:** add jq installation step and improve cache pruning logic ([e13a2cf](https://github.com/I-am-PUID-0/DUMB/commit/e13a2cf5a49e0186ef9eaf4d54924d12331138d7))
* **ci:** correct syntax error in cleanup-cache job ([4bfa6c2](https://github.com/I-am-PUID-0/DUMB/commit/4bfa6c2d9ccd8855e271f3b250a9140a42aa0a36))
* **ci:** enhance cache pruning logic to manage manifest retention ([3ac894b](https://github.com/I-am-PUID-0/DUMB/commit/3ac894b798ce9ea040a9441974c8592962ed0fdc))
* **ci:** enhance cleanup-cache job with new parameters and improved pruning logic ([9b51c7b](https://github.com/I-am-PUID-0/DUMB/commit/9b51c7bc3557b28f0f8cc5528173fc6eb44cc96b))
* **ci:** enhance outputs in build jobs with OCI media types and compression options ([53f9351](https://github.com/I-am-PUID-0/DUMB/commit/53f93515db8245b8d7a9ea4e0d805e7ddf8de22e))
* **ci:** improve error handling and manifest processing in cleanup-cache job ([7c2da17](https://github.com/I-am-PUID-0/DUMB/commit/7c2da1761eb276342af4cf786135fb250b06e27f))
* **config:** eliminate unsafe exec() from python config handling ([99373fc](https://github.com/I-am-PUID-0/DUMB/commit/99373fc847311f487b6c346085f2510bfe534bf2))
* **core:** add ToS for Plex Media Server and Emby ([99373fc](https://github.com/I-am-PUID-0/DUMB/commit/99373fc847311f487b6c346085f2510bfe534bf2))
* **dumb_config:** set use_embedded_rclone false as default ([20465f6](https://github.com/I-am-PUID-0/DUMB/commit/20465f6e10b9107101db298dc2a863ef904396d5))
* **dumb_config:** set use_embedded_rclone true as default ([8f3b610](https://github.com/I-am-PUID-0/DUMB/commit/8f3b6105d1be40ca2ea118f8c9ae3eac3a484765))
* **rclone:** sets the key_type for the rclone config ([ca2893f](https://github.com/I-am-PUID-0/DUMB/commit/ca2893fb465cf2862fde521b3b63bf39dc79fa8f))


### 🤡 Other Changes

* Fixes typo in description ([7720489](https://github.com/I-am-PUID-0/DUMB/commit/7720489a331c14856961886487dbe9c605b52001))


### 📖 Documentation

* **api:** Updates rclone description ([6665952](https://github.com/I-am-PUID-0/DUMB/commit/666595294c1b33d53aff267291b12dbf1636974c))
* update docker-compose.yml ([d47e632](https://github.com/I-am-PUID-0/DUMB/commit/d47e6326512a189c2d7bdefe826dc91bd4bcdd6c))


### 🚀 CI/CD Pipeline

* **docker:** Refactor Docker build workflow ([d2aafc2](https://github.com/I-am-PUID-0/DUMB/commit/d2aafc2b3065f078c2545297f6e97d00c477fc7f))
* **workflow:** fix cleanup-cache job in docker-image.yml ([4294668](https://github.com/I-am-PUID-0/DUMB/commit/42946681dff53312f3e843478be0b2fa86585e72))


### 🛠️ Refactors

* **core:** enhance service startup logic ([18f24a6](https://github.com/I-am-PUID-0/DUMB/commit/18f24a66f79b1b285e5e6f14ee964467f21d43b9))
* **decypharr:** Improve provider folder mapping and fix embedded rclone mounts ([188a86e](https://github.com/I-am-PUID-0/DUMB/commit/188a86e9112059a6f380ca2284492b12ca75a6e4))
* **main:** simplify service configuration ([204b7f7](https://github.com/I-am-PUID-0/DUMB/commit/204b7f7e57c50b8005bcab920bc375e5c178841c))


### 🛠️ Build System

* **deps:** Update dependencies ([0f4fab0](https://github.com/I-am-PUID-0/DUMB/commit/0f4fab0f81c549d7a5a0eda2a42118830191d79a))
* **deps:** update dependencies in poetry.lock ([5b8af2c](https://github.com/I-am-PUID-0/DUMB/commit/5b8af2ce718e9931a931c46a896c9ffcac794cdd))

## [1.6.0](https://github.com/I-am-PUID-0/DUMB/compare/1.5.0...1.6.0) (2025-07-31)


### ✨ Features

* **config:** add data_root to dumb_config and schema; enhance symlink migration logic ([33dbadb](https://github.com/I-am-PUID-0/DUMB/commit/33dbadb5a37769df9bc580cb2078db40ee47b09e))

## [1.5.0](https://github.com/I-am-PUID-0/DUMB/compare/1.4.3...1.5.0) (2025-07-31)


### ✨ Features

* **bind-mounts:** consolidates bind mounts ([39f30e4](https://github.com/I-am-PUID-0/DUMB/commit/39f30e4c894195f30d35c5f63908d9b8f088a6c7))
* **migrate_and_symlink:** enable symlink support in data migration ([d1f5ee3](https://github.com/I-am-PUID-0/DUMB/commit/d1f5ee301b850a7c624f4f595e08eb3296cb59fa))

## [1.4.3](https://github.com/I-am-PUID-0/DUMB/compare/1.4.2...1.4.3) (2025-07-28)


### 🐛 Bug Fixes

* **docs:** update service documentation URLs to reflect new structure ([3ef7915](https://github.com/I-am-PUID-0/DUMB/commit/3ef791525b070346620966195cb65655365f04b5))


### 🛠️ Refactors

* **process:** refactor service start/stop/restart ([22c267d](https://github.com/I-am-PUID-0/DUMB/commit/22c267ddbcbd182194ddf6301cc961f3cd5cd7ce))

## [1.4.2](https://github.com/I-am-PUID-0/DUMB/compare/1.4.1...1.4.2) (2025-07-25)


### 🐛 Bug Fixes

* **config:** fixes null strings in config ([86fb9bc](https://github.com/I-am-PUID-0/DUMB/commit/86fb9bc6883c29f1e1a38c5a658454e09b78177e)), closes [#40](https://github.com/I-am-PUID-0/DUMB/issues/40)

## [1.4.1](https://github.com/I-am-PUID-0/DUMB/compare/1.4.0...1.4.1) (2025-07-23)


### 🐛 Bug Fixes

* **decypharr:** correct return value when config file is not found ([4ec1b68](https://github.com/I-am-PUID-0/DUMB/commit/4ec1b68dbd8ce768ac39d7663996fcbc8a3523fd))

## [1.4.0](https://github.com/I-am-PUID-0/DUMB/compare/1.3.2...1.4.0) (2025-07-23)


### ✨ Features

* **api:** expand API functionality ([f081132](https://github.com/I-am-PUID-0/DUMB/commit/f081132a134d47fe5f689c882d2d8bd9988028d6))
* **config:** add origin field to config ([f081132](https://github.com/I-am-PUID-0/DUMB/commit/f081132a134d47fe5f689c882d2d8bd9988028d6))
* **config:** enhance service management ([f081132](https://github.com/I-am-PUID-0/DUMB/commit/f081132a134d47fe5f689c882d2d8bd9988028d6))


### 🐛 Bug Fixes

* **decypharr:** handle missing config file gracefully ([f081132](https://github.com/I-am-PUID-0/DUMB/commit/f081132a134d47fe5f689c882d2d8bd9988028d6))
* **rclone:** prevent overwriting config with multiple instances ([f081132](https://github.com/I-am-PUID-0/DUMB/commit/f081132a134d47fe5f689c882d2d8bd9988028d6))
* **workflows:** correct echo command in cache cleanup ([a5124c6](https://github.com/I-am-PUID-0/DUMB/commit/a5124c686f55f056963efc293a264a75f8b0a34c))
* **zurg:** add version comparison during setup ([f081132](https://github.com/I-am-PUID-0/DUMB/commit/f081132a134d47fe5f689c882d2d8bd9988028d6))


### 🤡 Other Changes

* **deps:** update backend dependencies ([f081132](https://github.com/I-am-PUID-0/DUMB/commit/f081132a134d47fe5f689c882d2d8bd9988028d6))


### 🛠️ Refactors

* **rclone:** streamline setup logic and reduce redundancy ([f081132](https://github.com/I-am-PUID-0/DUMB/commit/f081132a134d47fe5f689c882d2d8bd9988028d6))

## [1.3.2](https://github.com/I-am-PUID-0/DUMB/compare/1.3.1...1.3.2) (2025-07-11)


### 🐛 Bug Fixes

* **docker:** correct environment variable reference for buildx cache root path ([5ded5fe](https://github.com/I-am-PUID-0/DUMB/commit/5ded5fea1b6e30f86ed2082c9b078d32d62793a4))
* **docker:** remove unnecessary variable assignment in cleanup-cache job ([08ddd0e](https://github.com/I-am-PUID-0/DUMB/commit/08ddd0ea1482afd6fa2695203ff06eb9dc3f8051))


### 🚀 CI/CD Pipeline

* **workflows:** parallel docker build ([bd3f4bc](https://github.com/I-am-PUID-0/DUMB/commit/bd3f4bcd99df6352e6d769b7a3cf3a1b50af6a1e))


### 🛠️ Build System

* **docker:** add checkout action to setup job for version and repository variables ([af043f5](https://github.com/I-am-PUID-0/DUMB/commit/af043f55ede69bcdbc125ff1d1fcb4fd6b18ca1a))
* **docker:** add cleanup-cache job to prune buildx cache after builds ([1474db1](https://github.com/I-am-PUID-0/DUMB/commit/1474db1078c25cdd91614b4a0015126112b89883))
* **docker:** add image tag selection and pull step for version extraction ([4804ca5](https://github.com/I-am-PUID-0/DUMB/commit/4804ca5e9f970a4678eb093d156acd0a59840779))
* **docker:** add python3 make g++ git ca-certificates to dumb frontend build ([f4cfc3f](https://github.com/I-am-PUID-0/DUMB/commit/f4cfc3f69bf0be2edbe38c3f717a5655d6ff7b25))
* **docker:** change to use /dev/shm ([9b5ac34](https://github.com/I-am-PUID-0/DUMB/commit/9b5ac3428c4d3da9da7df8d029e98528a791f381))
* **docker:** enhance CI workflow by adding setup job for version and repository variables ([56afd5d](https://github.com/I-am-PUID-0/DUMB/commit/56afd5dc80969d4d99905c9121527f55eff98e92))
* **docker:** fix cleanup command in cli_debrid-builder to remove all extracted files ([7e8f92d](https://github.com/I-am-PUID-0/DUMB/commit/7e8f92d1e56f6ac20e8754febc6fb14cc0295c85))
* **docker:** optimize pnpm configuration for frontend builds ([7021918](https://github.com/I-am-PUID-0/DUMB/commit/70219182f16377410e1f32ada8991fd85e9d6091))
* **docker:** refactor Dockerfile to consolidate base image and streamline build stages ([44e646e](https://github.com/I-am-PUID-0/DUMB/commit/44e646e5d3147129dbb6f722d8d9e9c4dde84bb0))
* **docker:** refactor frontend build steps and improve npm configuration ([ee09571](https://github.com/I-am-PUID-0/DUMB/commit/ee095715758d44dcc3811577f802e00eff1dfeaa))
* **docker:** split pnpm build ([92c85cf](https://github.com/I-am-PUID-0/DUMB/commit/92c85cf20c3db9bcba0bfdf936c92b5d17570bc4))
* **docker:** test ramdisk for builds ([051d6b0](https://github.com/I-am-PUID-0/DUMB/commit/051d6b09375f61049b9330e388b8bd2feb24e39f))
* **docker:** update environment variable handling to use GITHUB_OUTPUT instead of GITHUB_ENV ([76494d6](https://github.com/I-am-PUID-0/DUMB/commit/76494d6abc80d24bb8a2c900be0f7395874cf187))

## [1.3.1](https://github.com/I-am-PUID-0/DUMB/compare/1.3.0...1.3.1) (2025-06-30)


### 🤡 Other Changes

* **deps:** bump fastapi from 0.115.12 to 0.115.14 ([#19](https://github.com/I-am-PUID-0/DUMB/issues/19)) ([4fa13c8](https://github.com/I-am-PUID-0/DUMB/commit/4fa13c88c507df9d88893a48d56a8487eb8a0f79))
* update docker-compose.yml ([e67185e](https://github.com/I-am-PUID-0/DUMB/commit/e67185e0b8045dab2f870186ef8eddc6f1ab37a8))


### 📖 Documentation

* **readme:** Minor readme tweak ([#21](https://github.com/I-am-PUID-0/DUMB/issues/21)) ([e1283bc](https://github.com/I-am-PUID-0/DUMB/commit/e1283bcc25695cc2a1a072a1b6014949b1d15f6e))
* **readme:** refine project list and update usage notes ([2d7a98c](https://github.com/I-am-PUID-0/DUMB/commit/2d7a98c5f004c00c32d25276e9a4b5eb28e0921c))
* **readme:** update compose to include /mnt/debrid ([1d29a0f](https://github.com/I-am-PUID-0/DUMB/commit/1d29a0fe7ddace329e1c29f855d950b1905b8fe9))
* **readme:** update project list with new entries and correct Discord link ([fa63133](https://github.com/I-am-PUID-0/DUMB/commit/fa63133fa842be97760b35ea250911b84eb12d1e))


### 🛠️ Build System

* **deps:** Upgrade dependencies ([d2f1d10](https://github.com/I-am-PUID-0/DUMB/commit/d2f1d10e97bdcae84ec306d3f6cf129feeee2b22))

## [1.3.0](https://github.com/I-am-PUID-0/DUMB/compare/1.2.1...1.3.0) (2025-06-27)


### ✨ Features

* **core:** Improve core service startup ([8226f42](https://github.com/I-am-PUID-0/DUMB/commit/8226f42c0ebee34a828309a06e4f4be57bf45ea9))
* **decypharr:** Adds patching to Decypharr config for default configuration ([8226f42](https://github.com/I-am-PUID-0/DUMB/commit/8226f42c0ebee34a828309a06e4f4be57bf45ea9))

## [1.2.1](https://github.com/I-am-PUID-0/DUMB/compare/1.2.0...1.2.1) (2025-06-26)


### 🐛 Bug Fixes

* **phalanx:** Updates Phalanx DB setup to support v0.55 ([353e21f](https://github.com/I-am-PUID-0/DUMB/commit/353e21f393ee0cc177673711ec8197caf7f635b4))
* **setup_pnpm_environment:** Addresses potential EAGAIN errors during pnpm install by checking both stdout and stderr. ([353e21f](https://github.com/I-am-PUID-0/DUMB/commit/353e21f393ee0cc177673711ec8197caf7f635b4))


### 🤡 Other Changes

* **gitignore:** Adds decypharr to gitignore. ([353e21f](https://github.com/I-am-PUID-0/DUMB/commit/353e21f393ee0cc177673711ec8197caf7f635b4))

## [1.2.0](https://github.com/I-am-PUID-0/DUMB/compare/1.1.1...1.2.0) (2025-06-25)


### ✨ Features

* **postgres:** add migration from legacy role 'DMB' to 'DUMB' ([63a5a05](https://github.com/I-am-PUID-0/DUMB/commit/63a5a055afc31b7e5928a160433e2d20b2ea2191))

## [1.1.1](https://github.com/I-am-PUID-0/DUMB/compare/1.1.0...1.1.1) (2025-06-24)


### 🐛 Bug Fixes

* **logs:** correct logical condition for process name checks ([5f86762](https://github.com/I-am-PUID-0/DUMB/commit/5f86762b57ca3b89f4fe7912faaa6fd8a2133ba4))

## [1.1.0](https://github.com/I-am-PUID-0/DUMB/compare/1.0.2...1.1.0) (2025-06-24)


### ✨ Features

* **plex:** add Plex server FriendlyName configuration ([666e2a1](https://github.com/I-am-PUID-0/DUMB/commit/666e2a17284675f7c92d37a6dc92882dc173879e))


### 🐛 Bug Fixes

* **api:** Add static plex url for frontend settings page ([666e2a1](https://github.com/I-am-PUID-0/DUMB/commit/666e2a17284675f7c92d37a6dc92882dc173879e))
* **plex:** claiming functionality ([666e2a1](https://github.com/I-am-PUID-0/DUMB/commit/666e2a17284675f7c92d37a6dc92882dc173879e))

## [1.0.2](https://github.com/I-am-PUID-0/DUMB/compare/1.0.1...1.0.2) (2025-06-24)


### 🐛 Bug Fixes

* **api:** add temp patches for dmbdb frontend ([6b76806](https://github.com/I-am-PUID-0/DUMB/commit/6b76806ea4f88b73d51743b7c41025db3bb032a6))

## [1.0.1](https://github.com/I-am-PUID-0/DUMB/compare/1.0.0...1.0.1) (2025-06-24)


### 🐛 Bug Fixes

* **config:** rename config files ([394e929](https://github.com/I-am-PUID-0/DUMB/commit/394e9298b29f66aaf8808cd709c189733792a97d))


### 🤡 Other Changes

* **deps:** bump python-dotenv from 1.1.0 to 1.1.1 ([#7](https://github.com/I-am-PUID-0/DUMB/issues/7)) ([5945b54](https://github.com/I-am-PUID-0/DUMB/commit/5945b5403829ac1f0c2fe84f0d5a1104d65c773a))

## [1.0.0](https://github.com/I-am-PUID-0/DUMB/commit/91ecaccf3d58b647b2ee1278b47f2767758582a6) (2025-06-20)


### ⚠ BREAKING CHANGES

* **DUMB:** initial DUMB push

### ✨ Features

* **DUMB:** initial DUMB push ([e212248](https://github.com/I-am-PUID-0/DUMB/commit/e2122487a50af15714929ffc5d0e3bd9d73fb160))
