# 构建缓存

## ccache 存到 Release

ccache 不再使用 Actions cache，改为存放在本仓库的预发布 Release 中：

- Release tag：`ccache-<android>-<kernel>`，例如 `ccache-android13-5.15`。
- 索引按 KMI、内核版本、配置指纹（含编译器版本）和源码指纹定位，记录各附件的大小和 SHA-256。
- 同一组缓存可能有多个按运行编号命名的索引（`<family>-<run_id>-<run_attempt>.json`），恢复时按附件上传时间取最新可用的一份。
- 本地 ccache 上限为 4 GiB。归档以 `tar.zst` 保存，每个附件最多 2037 MiB（约 1.99 GiB），超过时自动分卷。

配置指纹由缓存代数和功能开关生成，编译器版本从源码快照读取（`build.config.constants` 的 `CLANG_VERSION`，回退到 prebuilt 目录名）并写入指纹；ccache 本身使用 `CCACHE_COMPILERCHECK=none`，避免每次编译都哈希整个编译器。ccache 仍会检查编译参数和预处理输入来决定每条编译结果是否复用。

## 生命周期

1. 恢复同一 family 下最新发布的缓存；LTS 的 family 不含源码 digest，LTS 更新后可继续复用之前快照里未变化的编译结果。下载时并行处理分卷，校验大小和 SHA-256 后合并解压；解压到临时目录成功后再替换旧的 `~/.ccache`。无可用快照时继续冷编译。
2. 编译前重置 ccache 统计。构建成功后，只有在本次有新编译（`Misses > 0`）或没有恢复到缓存时，才保存一份新的快照；全部命中的构建不会重复上传 4 GiB 缓存。
3. 分卷全部上传后才发布索引，索引 create-only，并发任务各自写入自己的索引，不会覆盖已成功的快照。
4. 保存新快照后自动删除同一 family 的旧索引及其未被新快照引用的分卷，只保留最新一份。不同内核版本/配置使用不同 family（LTS 按 KMI/配置共用一个 family），因此各自保留一份最新缓存。

## 清理

- 旧快照已在保存新快照时自动清理；手动清理时按索引删除对应的归档分卷。
- 需要强制冷编译时，调大仓库变量 `GKI_CACHE_EPOCH`，或删除对应 KMI 的整个 `ccache-*` Release。

Bazel（6.1+）仍使用 Actions cache 的 `~/.cache/bazel`，本文件描述的 Release 缓存只作用于存在 `build/build.sh` 的 5.10/5.15 内核。

`Build Latest Kernels` 定时触发时默认使用仓库 `data/` 中保存的内核版本，避免每次追逐上游最新分支/tag 导致源码归档和 ccache 快照反复失效；手动触发时才默认检测上游最新分支和 tag。