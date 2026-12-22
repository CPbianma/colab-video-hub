package main

import (
	"colab-video-hub/internal/api"
	"colab-video-hub/internal/config"
	"colab-video-hub/internal/scheduler"
	"colab-video-hub/internal/store"
	"context"
	"errors"
	"log"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"
)

func main() {
	c, e := config.Load()
	if e != nil {
		log.Fatal(e)
	}
	db, e := store.Open(c.Data, c.Storage)
	if e != nil {
		log.Fatal(e)
	}
	q := &scheduler.Scheduler{DB: db, Config: c}
	if e = q.Sweep(time.Now()); e != nil {
		log.Fatal(e)
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	go q.Run(ctx)
	srv := &http.Server{Addr: c.Listen, Handler: api.New(q), ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 10 * time.Minute, IdleTimeout: 75 * time.Second, MaxHeaderBytes: 32 << 10}
	done := make(chan struct{})
	go func() {
		<-ctx.Done()
		timeout, cancel := context.WithTimeout(context.Background(), 12*time.Second)
		defer cancel()
		_ = srv.Shutdown(timeout)
		close(done)
	}()
	log.Printf("video hub listening on %s", c.Listen)
	if e = srv.ListenAndServe(); !errors.Is(e, http.ErrServerClosed) {
		log.Fatal(e)
	}
	<-done
}
