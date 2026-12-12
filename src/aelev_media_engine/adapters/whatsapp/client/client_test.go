package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"errors"
	"fmt"
	"image"
	"image/png"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waAdv"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"google.golang.org/protobuf/proto"
)

const (
	testCode      = "test-channel-invite"
	testAttemptID = "f16a8d47-baa1-4ec7-9a7d-92fd747c9874"
)

var testChannel = types.NewJID("120363000000000000", types.NewsletterServer)

func TestCLIFailureFramesContainNoProfileOrUnknownReason(t *testing.T) {
	for _, test := range []struct {
		args   []string
		input  string
		reason string
	}{
		{[]string{"pair"}, `{"targets":["not a valid code"]}`, "invalid_request"},
		{[]string{"run"}, `{"operation":"inspect","code":"test-channel-invite","session":"private-profile"}`, "invalid_session"},
		{[]string{"other"}, `{}`, "invalid_request"},
	} {
		var output bytes.Buffer
		serve(context.Background(), test.args, strings.NewReader(test.input+"\n"), &output)
		if output.String() != fmt.Sprintf("{\"event\":\"error\",\"reason\":%q}\n", test.reason) {
			t.Fatalf("unexpected frame for %v: %s", test.args, output.Bytes())
		}
	}
}

func TestPairingProducesPNGThenCompletes(t *testing.T) {
	qrEvents := make(chan whatsmeow.QRChannelItem, 2)
	qrEvents <- whatsmeow.QRChannelItem{Event: whatsmeow.QRChannelEventCode, Code: "local-example-only", Timeout: 20 * time.Second}
	qrEvents <- whatsmeow.QRChannelSuccess
	close(qrEvents)
	var emitted []frame
	reason := awaitPairing(context.Background(), qrEvents, func(item any) error {
		emitted = append(emitted, item.(frame))
		return nil
	})
	if reason != "" || len(emitted) != 1 || emitted[0].Event != "qr" || emitted[0].ExpiresIn != 20 {
		t.Fatalf("unexpected QR event or completion reason %q", reason)
	}
	const prefix = "data:image/png;base64,"
	base64PNG, found := strings.CutPrefix(emitted[0].QR, prefix)
	data, err := base64.StdEncoding.DecodeString(base64PNG)
	if !found || err != nil {
		t.Fatal("QR does not have a PNG data URL")
	}
	decoded, err := png.Decode(bytes.NewReader(data))
	if err != nil || decoded.Bounds().Dx() != 320 || decoded.Bounds().Dy() != 320 {
		t.Fatal("invalid QR PNG")
	}
}

func TestProfileSQLiteSnapshotRoundTrip(t *testing.T) {
	t.Setenv("TMPDIR", t.TempDir())
	ctx := context.Background()
	profile, err := openProfile(ctx, "")
	if err != nil {
		t.Fatal(err)
	}
	defer profile.cleanup()
	for path, expect := range map[string]os.FileMode{profile.directory: 0700, profile.path: 0600} {
		info, err := os.Stat(path)
		if err != nil || info.Mode().Perm() != expect {
			t.Fatalf("incorrect session file permissions for %s", filepath.Base(path))
		}
	}
	device := profile.client.Store
	deviceJID := types.NewJID("5555555555", types.DefaultUserServer)
	device.ID = &deviceJID
	device.Account = &waAdv.ADVSignedDeviceIdentity{
		Details: []byte("local-test"), AccountSignature: make([]byte, 64),
		AccountSignatureKey: make([]byte, 32), DeviceSignature: make([]byte, 64),
	}
	if err := device.Save(ctx); err != nil {
		t.Fatal(err)
	}
	snapshot, err := profile.snapshot()
	if err != nil {
		t.Fatal(err)
	}
	reopened, err := openProfile(ctx, snapshot)
	if err != nil {
		t.Fatal(err)
	}
	if reopened.client.Store.GetJID() != deviceJID {
		t.Fatal("restored SQLite has the wrong device")
	}
	reopened.cleanup()
	if _, err := os.Stat(reopened.directory); !os.IsNotExist(err) {
		t.Fatal("temporary SQLite directory still exists")
	}
}

func TestSnapshotRejectsTrailingDataAndOversize(t *testing.T) {
	valid, err := compressSnapshot(strings.NewReader(sqliteHeader + "test"))
	if err != nil {
		t.Fatal(err)
	}
	compressed, _ := base64.StdEncoding.DecodeString(valid)
	for _, data := range [][]byte{compressed[:len(compressed)-1], append(compressed, byte(1)), append(append([]byte{}, compressed...), compressed...)} {
		if err := restoreSnapshot(&bytes.Buffer{}, base64.StdEncoding.EncodeToString(data)); !errors.Is(err, errInvalidProfile) {
			t.Fatal("invalid snapshot was not rejected")
		}
	}
	input := ioOfBytes(maxProfileBytes)
	if _, err := compressSnapshot(input); !errors.Is(err, errInvalidProfile) {
		t.Fatal("oversized SQLite was not rejected")
	}
}

func ioOfBytes(size int) *bytes.Reader {
	return bytes.NewReader(append([]byte(sqliteHeader), make([]byte, size)...))
}

type mockNewsletter struct {
	inviteMetadata *types.NewsletterMetadata
	adminMetadata  *types.NewsletterMetadata
	inviteError    error
	adminError     error
	messages       []*types.NewsletterMessage
	lastLookup     whatsmeow.GetNewsletterMessagesParams
	lastSend       *waE2E.Message
	lastExtra      whatsmeow.SendRequestExtra
	sendError      error
}

func (mock *mockNewsletter) GetNewsletterInfoWithInvite(context.Context, string) (*types.NewsletterMetadata, error) {
	return mock.inviteMetadata, mock.inviteError
}

func (mock *mockNewsletter) GetNewsletterInfo(context.Context, types.JID) (*types.NewsletterMetadata, error) {
	return mock.adminMetadata, mock.adminError
}

func (mock *mockNewsletter) UploadNewsletter(_ context.Context, photo []byte, _ whatsmeow.MediaType) (whatsmeow.UploadResponse, error) {
	hash := sha256.Sum256(photo)
	return whatsmeow.UploadResponse{Handle: "media-handle", DirectPath: "/example", FileSHA256: hash[:], FileLength: uint64(len(photo))}, nil
}

func (mock *mockNewsletter) SendMessage(_ context.Context, chat types.JID, message *waE2E.Message, extra ...whatsmeow.SendRequestExtra) (whatsmeow.SendResponse, error) {
	mock.lastSend = message
	mock.lastExtra = extra[0]
	return whatsmeow.SendResponse{ID: extra[0].ID, ServerID: 17, Chat: chat}, mock.sendError
}

func (mock *mockNewsletter) GetNewsletterMessages(_ context.Context, _ types.JID, params *whatsmeow.GetNewsletterMessagesParams) ([]*types.NewsletterMessage, error) {
	mock.lastLookup = *params
	return mock.messages, nil
}

func TestAccessRequiresMatchingInviteJIDAndAdministratorRole(t *testing.T) {
	for _, test := range []struct {
		invite, joined string
		role           types.NewsletterRole
		id, expectedID types.JID
		want           string
	}{
		{testCode, testCode, types.NewsletterRoleOwner, testChannel, testChannel, ""},
		{testCode, "", types.NewsletterRoleAdmin, testChannel, testChannel, ""},
		{testCode, testCode, types.NewsletterRoleSubscriber, testChannel, testChannel, "not_channel_admin"},
		{"incorrect-code", testCode, types.NewsletterRoleOwner, testChannel, testChannel, "channel_mismatch"},
		{testCode, "incorrect-code", types.NewsletterRoleOwner, testChannel, testChannel, "channel_mismatch"},
		{testCode, testCode, types.NewsletterRoleOwner, types.NewJID("55555", types.DefaultUserServer), testChannel, "channel_mismatch"},
		{testCode, testCode, types.NewsletterRoleOwner, testChannel, types.NewJID("55555", types.NewsletterServer), "channel_mismatch"},
	} {
		client := &mockNewsletter{
			inviteMetadata: &types.NewsletterMetadata{ID: test.id, ThreadMeta: types.NewsletterThreadMetadata{InviteCode: test.invite}},
			adminMetadata: &types.NewsletterMetadata{
				ID: test.id, ThreadMeta: types.NewsletterThreadMetadata{InviteCode: test.joined},
				ViewerMeta: &types.NewsletterViewerMetadata{Role: test.role},
			},
		}
		_, reason := authorizedChannel(context.Background(), client, testCode, test.expectedID.String())
		if reason != test.want {
			t.Errorf("unexpected result for %s %s: %q, want %q", test.role, test.invite, reason, test.want)
		}
	}
}

func TestChannelDirectoryThrottlingDoesNotStartSend(t *testing.T) {
	ctx := context.Background()
	rateLimit := fmt.Errorf("read failed: %w", whatsmeow.ErrIQResourceLimit)
	client := &mockNewsletter{inviteError: rateLimit}
	if _, reason := authorizedChannel(ctx, client, testCode, testChannel.String()); reason != "rate_limited" {
		t.Fatalf("expected rate_limited for the public channel lookup, got %s", reason)
	}
	client.inviteError = nil
	client.inviteMetadata = &types.NewsletterMetadata{ID: testChannel, ThreadMeta: types.NewsletterThreadMetadata{InviteCode: testCode}}
	client.adminError = whatsmeow.ErrIQRateOverLimit
	if _, reason := authorizedChannel(ctx, client, testCode, testChannel.String()); reason != "rate_limited" {
		t.Fatalf("expected rate_limited for the administrator check, got %s", reason)
	}
	if result := unavailable("lookup", "rate_limited"); result.State != "unknown" {
		t.Fatal("rate limit incorrectly resolved an uncertain send")
	}
}

func TestSendAndLookupRequireExactImmutableNativePhoto(t *testing.T) {
	ctx := context.Background()
	var photo bytes.Buffer
	if err := png.Encode(&photo, image.NewRGBA(image.Rect(0, 0, 2, 2))); err != nil {
		t.Fatal(err)
	}
	request := runRequest{AttemptID: testAttemptID, Text: "Release note", Photo: photo.Bytes(), MediaType: "image/png"}
	client := &mockNewsletter{}
	ack := publish(ctx, client, testChannel, request)
	id := client.lastExtra.ID
	if len(id) != 22 || client.lastExtra.MediaHandle != "media-handle" || ack.State != "accepted" || ack.Reference != id+":17" {
		t.Fatal("expected acknowledged, unconfirmed native image publication")
	}
	request.Reference = ack.Reference
	match := types.NewsletterMessage{MessageServerID: 17, MessageID: id, Message: client.lastSend, Timestamp: time.Unix(700000, 0)}
	client.messages = []*types.NewsletterMessage{&match}
	result := lookup(ctx, client, testChannel, request)
	if result.State != "published" || result.PostID != "17" || result.PublishedAt != "1970-01-09T02:26:40Z" || client.lastLookup.Before != 18 {
		t.Fatalf("could not reconcile exact image: %+v", result)
	}
	for _, altered := range []types.NewsletterMessage{
		{MessageServerID: 17, MessageID: "", Message: client.lastSend, Timestamp: match.Timestamp},
		{MessageServerID: 18, MessageID: id, Message: client.lastSend, Timestamp: match.Timestamp},
		{MessageServerID: 17, MessageID: id, Message: &waE2E.Message{Conversation: proto.String(request.Text)}, Timestamp: match.Timestamp},
	} {
		client.messages = []*types.NewsletterMessage{&altered}
		if result := lookup(ctx, client, testChannel, request); result.State != "unknown" {
			t.Fatalf("accepted a different image or post: %+v", result)
		}
	}
	changed := proto.Clone(client.lastSend).(*waE2E.Message)
	changed.ImageMessage.FileSHA256[0] ^= 1
	match.Message = changed
	client.messages = []*types.NewsletterMessage{&match}
	if result := lookup(ctx, client, testChannel, request); result.State != "unknown" {
		t.Fatalf("accepted the wrong file: %+v", result)
	}
}

func TestUnknownSendCanBeRecoveredViaMessageIDWithoutResending(t *testing.T) {
	ctx := context.Background()
	request := runRequest{AttemptID: testAttemptID, Text: "example"}
	client := &mockNewsletter{sendError: errors.New("network went away")}
	result := publish(ctx, client, testChannel, request)
	if result.State != "unknown" || result.Reference != "" {
		t.Fatal("an external transport error falsely confirmed the send")
	}
	if result := lookup(ctx, client, testChannel, request); result.State != "unknown" {
		t.Fatal("a lookup miss falsely ruled out the send")
	}
	client.messages = []*types.NewsletterMessage{{
		MessageServerID: 17, MessageID: client.lastExtra.ID, Timestamp: time.Unix(700000, 0),
		Message: &waE2E.Message{ExtendedTextMessage: &waE2E.ExtendedTextMessage{Text: proto.String(request.Text)}},
	}}
	if result := lookup(ctx, client, testChannel, request); result.State != "published" || result.PostID != "17" {
		t.Fatal("could not reconcile text via deterministic message ID")
	}
	request.PostID = "17"
	if result := lookup(ctx, client, testChannel, request); result.State != "published" || client.lastLookup.Before != 18 {
		t.Fatal("the lookup must use the post ID from the link")
	}
	request.PostID = "19"
	if result := lookup(ctx, client, testChannel, request); result.State != "unknown" || client.lastLookup.Before != 20 {
		t.Fatal("the server ID must match the link")
	}
	request.PostID = "17"
	client.messages[0].MessageID = "other"
	if result := lookup(ctx, client, testChannel, request); result.State != "unknown" {
		t.Fatal("the message ID must match the attempt")
	}
}
