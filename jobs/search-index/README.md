# Search index

Re-indexes your files and conversation logs every night so [`../../search/`](../../search/) stays current. The indexer skips unchanged files, so a nightly run is fast. It makes no Claude call.

Set up `search/` first (see its README), then:

```bash
mkdir -p ~/tasks/com.claude.search-index
cp jobs/search-index/{run.sh,task.plist} ~/tasks/com.claude.search-index/
```

Replace `YOUR_USERNAME` in `task.plist`. If this repo is not at `~/claude-home-base`, change `SEARCH_DIR` in `run.sh`.

```bash
bash -n ~/tasks/com.claude.search-index/run.sh
ln -s ../../tasks/com.claude.search-index/task.plist ~/Library/LaunchAgents/com.claude.search-index.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.claude.search-index.plist
launchctl kickstart gui/$(id -u)/com.claude.search-index
tail ~/tasks/com.claude.search-index/logs/run.log
```

The log ends with `index done (exit=0)` when it worked.
