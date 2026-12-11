package main

import (
	"bytes"
	"compress/gzip"
	"context"
	"encoding/base64"
	"errors"
	"io"
	"net/url"
	"os"
	"path/filepath"

	_ "github.com/mattn/go-sqlite3"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/store/sqlstore"
)

const (
	maxCompressedProfileBytes = 1 << 20
	maxProfileBytes           = 16 << 20
	maxEncodedProfileBytes    = 4 * ((maxCompressedProfileBytes + 2) / 3)
)

var errInvalidProfile = errors.New("invalid profile")

const sqliteHeader = "SQLite format 3\x00"

type deviceProfile struct {
	directory string
	path      string
	store     *sqlstore.Container
	client    *whatsmeow.Client
	ctx       context.Context
	cancel    context.CancelFunc
}

func openProfile(ctx context.Context, snapshot string) (*deviceProfile, error) {
	directory, err := os.MkdirTemp("", "wa-session-")
	if err != nil {
		return nil, err
	}
	sessionContext, cancel := context.WithCancel(ctx)
	profile := &deviceProfile{
		directory: directory, path: filepath.Join(directory, "profile.db"), ctx: sessionContext, cancel: cancel,
	}
	if err := profile.connectStore(sessionContext, snapshot); err != nil {
		profile.cleanup()
		return nil, err
	}
	return profile, nil
}

func (profile *deviceProfile) connectStore(ctx context.Context, snapshot string) error {
	file, err := os.OpenFile(profile.path, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err != nil {
		return err
	}
	if snapshot != "" {
		if err := restoreSnapshot(file, snapshot); err != nil {
			_ = file.Close()
			return err
		}
	}
	if err := file.Close(); err != nil {
		return err
	}
	uri := url.URL{Scheme: "file", Path: profile.path, RawQuery: "_foreign_keys=on&_journal_mode=DELETE&_busy_timeout=2000"}
	profile.store, err = sqlstore.New(ctx, "sqlite3", uri.String(), nil)
	if err != nil {
		return err
	}
	device, err := profile.store.GetFirstDevice(ctx)
	if err != nil {
		return err
	}
	if snapshot != "" && (device.ID == nil || device.ID.IsEmpty()) {
		return errInvalidProfile
	}
	profile.client = whatsmeow.NewClient(device, nil)
	profile.client.BackgroundEventCtx = ctx
	profile.client.EnableAutoReconnect = false
	profile.client.DisableLoginAutoReconnect = snapshot != ""
	profile.client.ManualHistorySyncDownload = true
	return nil
}

func (profile *deviceProfile) close() error {
	profile.cancel()
	if profile.client != nil {
		profile.client.Disconnect()
		profile.client = nil
	}
	if profile.store == nil {
		return nil
	}
	err := profile.store.Close()
	profile.store = nil
	return err
}

func (profile *deviceProfile) cleanup() {
	_ = profile.close()
	_ = os.RemoveAll(profile.directory)
}

func (profile *deviceProfile) snapshot() (string, error) {
	if err := profile.close(); err != nil {
		return "", err
	}
	file, err := os.Open(profile.path)
	if err != nil {
		return "", err
	}
	defer file.Close()
	return compressSnapshot(file)
}

func compressSnapshot(reader io.Reader) (string, error) {
	var output bytes.Buffer
	compressor := gzip.NewWriter(&output)
	size, err := io.Copy(compressor, io.LimitReader(reader, maxProfileBytes+1))
	closeError := compressor.Close()
	if err != nil || closeError != nil || size < int64(len(sqliteHeader)) || size > maxProfileBytes || output.Len() > maxCompressedProfileBytes {
		return "", errInvalidProfile
	}
	return base64.StdEncoding.EncodeToString(output.Bytes()), nil
}

func restoreSnapshot(target io.Writer, snapshot string) error {
	if len(snapshot) > maxEncodedProfileBytes {
		return errInvalidProfile
	}
	compressed, err := base64.StdEncoding.Strict().DecodeString(snapshot)
	if err != nil || len(compressed) > maxCompressedProfileBytes {
		return errInvalidProfile
	}
	buffer := bytes.NewReader(compressed)
	reader, err := gzip.NewReader(buffer)
	if err != nil {
		return errInvalidProfile
	}
	defer reader.Close()
	reader.Multistream(false)
	header := make([]byte, len(sqliteHeader))
	if _, err := io.ReadFull(reader, header); err != nil || string(header) != sqliteHeader {
		return errInvalidProfile
	}
	if _, err := target.Write(header); err != nil {
		return err
	}
	limit := int64(maxProfileBytes - len(sqliteHeader))
	size, err := io.Copy(target, io.LimitReader(reader, limit+1))
	if err != nil || size > limit || buffer.Len() != 0 {
		return errInvalidProfile
	}
	return nil
}
