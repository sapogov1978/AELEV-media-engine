package main

import (
	"bufio"
	"context"
	"encoding/base64"
	"encoding/json"
	"io"
	"os"
	"os/signal"
	"regexp"
	"strings"
	"syscall"
	"time"
	"unicode/utf8"

	"github.com/skip2/go-qrcode"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/types/events"
)

const (
	maxWireBytes = 9 << 20
	pairTimeout  = 170 * time.Second
	runTimeout   = 16 * time.Second
)

var invitePattern = regexp.MustCompile(`^[a-zA-Z0-9_-]{12,128}$`)

func validChannelName(name string) bool {
	return strings.TrimSpace(name) != "" && utf8.RuneCountInString(name) <= 300
}

type pairRequest struct {
	Targets []string `json:"targets"`
}

type channel struct {
	Code string `json:"code"`
	JID  string `json:"jid"`
	Name string `json:"name"`
}

type frame struct {
	Event           string    `json:"event"`
	State           string    `json:"state,omitempty"`
	Reason          string    `json:"reason,omitempty"`
	QR              string    `json:"qr,omitempty"`
	ExpiresIn       int       `json:"expires_in,omitempty"`
	Session         string    `json:"session,omitempty"`
	Channels        []channel `json:"channels,omitempty"`
	ChannelID       string    `json:"channel_id,omitempty"`
	Name            string    `json:"name,omitempty"`
	SubscriberCount *int      `json:"subscriber_count,omitempty"`
	Reference       string    `json:"reference,omitempty"`
	PostID          string    `json:"post_id,omitempty"`
	PublishedAt     string    `json:"published_at,omitempty"`
}

func readRequest(input io.Reader, request any) bool {
	line := bufio.NewScanner(input)
	line.Buffer(make([]byte, 4096), maxWireBytes+1)
	return line.Scan() && json.Unmarshal(line.Bytes(), request) == nil
}

func errorFrame(reason string) frame {
	return frame{Event: "error", Reason: reason}
}

func serve(ctx context.Context, args []string, input io.Reader, output io.Writer) {
	encoder := json.NewEncoder(output)
	response := errorFrame("invalid_request")
	if len(args) == 1 {
		switch args[0] {
		case "pair":
			var request pairRequest
			if readRequest(input, &request) && validPairRequest(request) {
				ctx, cancel := context.WithTimeout(ctx, pairTimeout)
				defer cancel()
				response = pair(ctx, request, encoder.Encode)
			}
		case "run":
			var request runRequest
			if readRequest(input, &request) && request.validate() {
				ctx, cancel := context.WithTimeout(ctx, runTimeout)
				defer cancel()
				response = run(ctx, request)
			}
		}
	}
	_ = encoder.Encode(response)
}

func validPairRequest(request pairRequest) bool {
	seen := make(map[string]bool, len(request.Targets))
	for _, code := range request.Targets {
		if !invitePattern.MatchString(code) || seen[code] {
			return false
		}
		seen[code] = true
	}
	return len(seen) > 0
}

func watchAuthentication(client *whatsmeow.Client) <-chan string {
	status := make(chan string, 1)
	client.AddEventHandler(func(event any) {
		var reason string
		switch event.(type) {
		case *events.Connected:
		case *events.LoggedOut:
			reason = "invalid_session"
		case *events.ConnectFailure, *events.ClientOutdated, *events.TemporaryBan:
			reason = "connect_failed"
		default:
			return
		}
		select {
		case status <- reason:
		default:
		}
	})
	return status
}

func awaitAuthentication(ctx context.Context, client *whatsmeow.Client, status <-chan string) string {
	ticker := time.NewTicker(50 * time.Millisecond)
	defer ticker.Stop()
	for {
		if client.IsLoggedIn() && client.IsConnected() {
			return ""
		}
		select {
		case reason := <-status:
			return reason
		case <-ctx.Done():
			return "connect_failed"
		case <-ticker.C:
		}
	}
}

func pair(ctx context.Context, request pairRequest, emit func(any) error) frame {
	profile, err := openProfile(ctx, "")
	if err != nil {
		return errorFrame("session_unavailable")
	}
	defer profile.cleanup()
	ctx = profile.ctx
	status := watchAuthentication(profile.client)
	qrEvents, err := profile.client.GetQRChannel(ctx)
	if err != nil {
		return errorFrame("pairing_failed")
	}
	if err := profile.client.ConnectContext(ctx); err != nil {
		return errorFrame("connect_failed")
	}
	if reason := awaitPairing(ctx, qrEvents, emit); reason != "" {
		return errorFrame(reason)
	}
	if reason := awaitAuthentication(ctx, profile.client, status); reason != "" {
		return errorFrame(reason)
	}

	channels := make([]channel, 0, len(request.Targets))
	for _, code := range request.Targets {
		metadata, reason := authorizedChannel(ctx, profile.client, code, "")
		if reason != "" {
			return errorFrame(reason)
		}
		if !validChannelName(metadata.ThreadMeta.Name.Text) {
			return errorFrame("channel_unavailable")
		}
		channels = append(channels, channel{
			Code: code,
			JID:  metadata.ID.String(),
			Name: metadata.ThreadMeta.Name.Text,
		})
	}
	session, err := profile.snapshot()
	if err != nil {
		return errorFrame("session_unavailable")
	}
	return frame{Event: "linked", Session: session, Channels: channels}
}

func awaitPairing(ctx context.Context, qrEvents <-chan whatsmeow.QRChannelItem, emit func(any) error) string {
	for {
		select {
		case event, ok := <-qrEvents:
			if !ok {
				return "pairing_failed"
			}
			switch event.Event {
			case whatsmeow.QRChannelEventCode:
				png, err := qrcode.Encode(event.Code, qrcode.Medium, 320)
				if err != nil || event.Timeout < time.Second {
					return "pairing_failed"
				}
				if err := emit(frame{
					Event: "qr", QR: "data:image/png;base64," + base64.StdEncoding.EncodeToString(png),
					ExpiresIn: int(event.Timeout / time.Second),
				}); err != nil {
					return "pairing_failed"
				}
			case whatsmeow.QRChannelSuccess.Event:
				return ""
			case whatsmeow.QRChannelTimeout.Event:
				return "pairing_expired"
			default:
				return "pairing_failed"
			}
		case <-ctx.Done():
			return "pairing_expired"
		}
	}
}

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	serve(ctx, os.Args[1:], os.Stdin, os.Stdout)
}
