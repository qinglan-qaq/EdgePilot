package main

import "flag"

func main() {
	workspaceID := flag.String("workspace-id", "", "workspace id")
	localDir := flag.String("local-dir", "", "local directory")
	cloudURL := flag.String("cloud-ws-url", "", "cloud websocket url")
	dbPath := flag.String("db", "", "bbolt path")
	debounce := flag.Int("debounce-ms", 200, "debounce milliseconds")
	flag.Parse()
	_ = workspaceID
	_ = localDir
	_ = cloudURL
	_ = dbPath
	_ = debounce
}
