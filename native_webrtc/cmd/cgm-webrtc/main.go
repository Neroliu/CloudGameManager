package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"log"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/neroliu/cloudgame-manager/native-webrtc/internal/protocol/mihoyo"
	"github.com/neroliu/cloudgame-manager/native-webrtc/internal/server"
)

func main() {
	listenAddr := flag.String("listen", "127.0.0.1:9225", "HTTP/WebSocket listen address")
	token := flag.String("token", "", "Optional bearer token for /api/* authentication")
	dataDir := flag.String("data-dir", os.Getenv("CGM_WEBRTC_DATA_DIR"), "Optional directory for persistent cloud_data storage")
	showVersion := flag.Bool("version", false, "Print version and exit")
	flag.Parse()

	if *showVersion {
		fmt.Printf("cgm-webrtc %s (protocols=welink,mihoyo codecs=h264,opus)\n", server.Version)
		return
	}

	if *dataDir != "" {
		mihoyo.SetDefaultCloudDataDir(*dataDir)
	}

	srv := server.New(*token, nil)
	httpServer := &http.Server{
		Addr:              *listenAddr,
		Handler:           srv.Handler(),
		ReadHeaderTimeout: 10 * time.Second,
	}

	sigCh := make(chan os.Signal, 2)
	signal.Notify(sigCh, syscall.SIGINT, syscall.SIGTERM)

	errCh := make(chan error, 1)
	go func() {
		log.Printf("cgm-webrtc %s listening on %s (auth=%v)", server.Version, *listenAddr, *token != "")
		if err := httpServer.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
			errCh <- err
		}
		close(errCh)
	}()

	select {
	case sig := <-sigCh:
		log.Printf("cgm-webrtc received signal %v, shutting down gracefully", sig)
	case err := <-errCh:
		if err != nil {
			log.Fatalf("cgm-webrtc server error: %v", err)
		}
		return
	}

	// Gracefully close all active WebRTC sessions first (sends WeLink 用户主动退出 / miHoYo StopGameReq).
	srv.CloseAll()

	shutdownCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if err := httpServer.Shutdown(shutdownCtx); err != nil {
		log.Printf("cgm-webrtc HTTP shutdown error: %v", err)
	}
	log.Printf("cgm-webrtc stopped cleanly")
}
