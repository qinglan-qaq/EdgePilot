// Minimal transparent TCP -> Docker unix-socket forwarder for the showcase.
//
// HAProxy (docker-socket-proxy) buffers and re-chunks the hijacked
// ``/exec/{id}/start`` response, so docker-py's raw-socket demultiplexer sees
// HTTP chunk framing instead of Docker stream frames: stdout/stderr vanish and
// every exec pays a 10s keep-alive timeout.  A byte-for-byte TCP splice keeps
// the Docker HTTP connection (including hijacks) intact.
//
// This service is only reachable on the compose-internal network and publishes
// no port; the workspace-engine is its sole client.
package main

import (
	"io"
	"log"
	"net"
	"os"
)

const (
	listenAddress = ":2375"
	upstreamPath  = "/var/run/docker.sock"
)

func splice(left, right net.Conn) {
	done := make(chan struct{}, 2)
	go func() {
		_, _ = io.Copy(left, right)
		_ = left.(interface{ CloseWrite() error }).CloseWrite()
		done <- struct{}{}
	}()
	go func() {
		_, _ = io.Copy(right, left)
		_ = right.(interface{ CloseWrite() error }).CloseWrite()
		done <- struct{}{}
	}()
	<-done
	<-done
	_ = left.Close()
	_ = right.Close()
}

func main() {
	listener, err := net.Listen("tcp", listenAddress)
	if err != nil {
		log.Fatalf("docker-proxy: listen %s: %v", listenAddress, err)
	}
	log.Printf("docker-proxy: forwarding %s -> %s", listenAddress, upstreamPath)
	for {
		client, err := listener.Accept()
		if err != nil {
			log.Printf("docker-proxy: accept: %v", err)
			continue
		}
		upstream, err := net.Dial("unix", upstreamPath)
		if err != nil {
			log.Printf("docker-proxy: dial %s: %v", upstreamPath, err)
			_ = client.Close()
			continue
		}
		go splice(client, upstream)
	}
}

func init() {
	// Keep the binary quiet under `docker compose logs` unless something fails.
	log.SetOutput(os.Stderr)
}
