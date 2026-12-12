package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"math"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/google/uuid"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"google.golang.org/protobuf/proto"
)

const maxPhotoBytes = 5 << 20

var channelIDPattern = regexp.MustCompile(`^[1-9][0-9]{0,31}@newsletter$`)

type runRequest struct {
	Operation string `json:"operation"`
	Session   string `json:"session"`
	Code      string `json:"code"`
	ChannelID string `json:"channel_id"`
	AttemptID string `json:"attempt_id"`
	Text      string `json:"text"`
	Photo     []byte `json:"photo"`
	MediaType string `json:"media_type"`
	Reference string `json:"reference"`
	PostID    string `json:"post_id"`
}

func (request runRequest) validate() bool {
	if !invitePattern.MatchString(request.Code) || request.Session == "" || len(request.Session) > maxEncodedProfileBytes {
		return false
	}
	if request.PostID != "" && (request.Operation != "lookup" || request.Reference != "" || parseServerID(request.PostID) == 0) {
		return false
	}
	if request.Operation == "inspect" {
		return request.ChannelID == "" || channelIDPattern.MatchString(request.ChannelID)
	}
	if request.Operation != "publish" && request.Operation != "lookup" {
		return false
	}
	if !channelIDPattern.MatchString(request.ChannelID) || messageID(request.AttemptID) == "" || strings.TrimSpace(request.Text) == "" {
		return false
	}
	if request.Reference != "" {
		if request.Operation != "lookup" || referenceServerID(request.Reference, messageID(request.AttemptID)) == 0 {
			return false
		}
	}
	if len(request.Photo) == 0 {
		return request.MediaType == ""
	}
	return len(request.Photo) <= maxPhotoBytes && (request.MediaType == "image/jpeg" || request.MediaType == "image/png") &&
		http.DetectContentType(request.Photo) == request.MediaType
}

type newsletterDirectory interface {
	GetNewsletterInfoWithInvite(context.Context, string) (*types.NewsletterMetadata, error)
	GetNewsletterInfo(context.Context, types.JID) (*types.NewsletterMetadata, error)
}

type newsletterClient interface {
	UploadNewsletter(context.Context, []byte, whatsmeow.MediaType) (whatsmeow.UploadResponse, error)
	SendMessage(context.Context, types.JID, *waE2E.Message, ...whatsmeow.SendRequestExtra) (whatsmeow.SendResponse, error)
	GetNewsletterMessages(context.Context, types.JID, *whatsmeow.GetNewsletterMessagesParams) ([]*types.NewsletterMessage, error)
}

func authorizedChannel(ctx context.Context, client newsletterDirectory, code, expectedID string) (*types.NewsletterMetadata, string) {
	public, err := client.GetNewsletterInfoWithInvite(ctx, code)
	if err != nil || public == nil {
		return nil, channelReadFailure(err)
	}
	if public.ThreadMeta.InviteCode != code || !channelIDPattern.MatchString(public.ID.String()) ||
		(expectedID != "" && public.ID.String() != expectedID) {
		return nil, "channel_mismatch"
	}
	metadata, err := client.GetNewsletterInfo(ctx, public.ID)
	if err != nil || metadata == nil {
		return nil, channelReadFailure(err)
	}
	if metadata.ID != public.ID || (metadata.ThreadMeta.InviteCode != "" && metadata.ThreadMeta.InviteCode != code) {
		return nil, "channel_mismatch"
	}
	if metadata.ViewerMeta == nil || (metadata.ViewerMeta.Role != types.NewsletterRoleAdmin && metadata.ViewerMeta.Role != types.NewsletterRoleOwner) {
		return nil, "not_channel_admin"
	}
	if state := metadata.State.Type; state != "" && state != types.NewsletterStateActive {
		return nil, "channel_unavailable"
	}
	if metadata.ThreadMeta.Name.Text == "" {
		metadata.ThreadMeta.Name.Text = public.ThreadMeta.Name.Text
	}
	return metadata, ""
}

func channelReadFailure(err error) string {
	if errors.Is(err, whatsmeow.ErrIQResourceLimit) || errors.Is(err, whatsmeow.ErrIQRateOverLimit) {
		return "rate_limited"
	}
	return "channel_unavailable"
}

func unavailable(operation, reason string) frame {
	if operation == "lookup" {
		return frame{Event: "result", State: "unknown", Reason: reason}
	}
	return frame{Event: "result", State: "refused", Reason: reason}
}

func run(ctx context.Context, request runRequest) (response frame) {
	profile, err := openProfile(ctx, request.Session)
	if err != nil {
		return errorFrame("invalid_session")
	}
	defer profile.cleanup()
	ctx = profile.ctx
	defer func() {
		if snapshot, err := profile.snapshot(); err == nil {
			response.Session = snapshot
		}
	}()
	status := watchAuthentication(profile.client)
	if err := profile.client.ConnectContext(ctx); err != nil {
		return unavailable(request.Operation, "connect_failed")
	}
	if reason := awaitAuthentication(ctx, profile.client, status); reason != "" {
		return unavailable(request.Operation, reason)
	}
	metadata, reason := authorizedChannel(ctx, profile.client, request.Code, request.ChannelID)
	if reason != "" {
		return unavailable(request.Operation, reason)
	}
	switch request.Operation {
	case "inspect":
		if !validChannelName(metadata.ThreadMeta.Name.Text) {
			return unavailable(request.Operation, "channel_unavailable")
		}
		result := frame{
			Event: "result", State: "ready", ChannelID: metadata.ID.String(),
			Name: metadata.ThreadMeta.Name.Text,
		}
		if metadata.ThreadMeta.SubscriberCount > 0 {
			result.SubscriberCount = &metadata.ThreadMeta.SubscriberCount
		}
		return result
	case "publish":
		return publish(ctx, profile.client, metadata.ID, request)
	default:
		return lookup(ctx, profile.client, metadata.ID, request)
	}
}

func messageID(attemptID string) types.MessageID {
	parsed, err := uuid.Parse(attemptID)
	if err != nil || parsed == uuid.Nil || !strings.EqualFold(parsed.String(), attemptID) {
		return ""
	}
	hash := sha256.Sum256(parsed[:])
	return whatsmeow.WebMessageIDPrefix + strings.ToUpper(hex.EncodeToString(hash[:9]))
}

func reference(messageID types.MessageID, serverID int) string {
	return messageID + ":" + strconv.Itoa(serverID)
}

func referenceServerID(value string, expectedMessageID types.MessageID) int {
	id, decimal, ok := strings.Cut(value, ":")
	if !ok || id != expectedMessageID {
		return 0
	}
	return parseServerID(decimal)
}

func parseServerID(decimal string) int {
	serverID, err := strconv.Atoi(decimal)
	if err != nil || serverID <= 0 || serverID == math.MaxInt || strconv.Itoa(serverID) != decimal {
		return 0
	}
	return serverID
}

func publish(ctx context.Context, client newsletterClient, target types.JID, request runRequest) frame {
	message := &waE2E.Message{Conversation: proto.String(request.Text)}
	extra := whatsmeow.SendRequestExtra{ID: messageID(request.AttemptID)}
	if len(request.Photo) > 0 {
		upload, err := client.UploadNewsletter(ctx, request.Photo, whatsmeow.MediaImage)
		if err != nil || upload.Handle == "" || upload.DirectPath == "" {
			return unavailable("publish", "media_failed")
		}
		message = &waE2E.Message{ImageMessage: &waE2E.ImageMessage{
			Caption: &request.Text, Mimetype: &request.MediaType, URL: &upload.URL,
			DirectPath: &upload.DirectPath, FileSHA256: upload.FileSHA256, FileLength: &upload.FileLength,
		}}
		extra.MediaHandle = upload.Handle
	}
	ack, err := client.SendMessage(ctx, target, message, extra)
	if err != nil || ack.ID != extra.ID || ack.Chat != target || ack.ServerID <= 0 || ack.ServerID == math.MaxInt {
		return frame{Event: "result", State: "unknown", Reason: "send_unconfirmed"}
	}
	return frame{Event: "result", State: "accepted", Reference: reference(ack.ID, ack.ServerID)}
}

func lookup(ctx context.Context, client newsletterClient, target types.JID, request runRequest) frame {
	id := messageID(request.AttemptID)
	knownServerID := referenceServerID(request.Reference, id)
	if request.PostID != "" {
		knownServerID = parseServerID(request.PostID)
		if knownServerID == 0 || request.Reference != "" {
			return unavailable("lookup", "lookup_unconfirmed")
		}
	}
	params := &whatsmeow.GetNewsletterMessagesParams{Count: 30}
	if knownServerID > 0 {
		params.Before = knownServerID + 1
	}
	messages, err := client.GetNewsletterMessages(ctx, target, params)
	if err == nil {
		for _, item := range messages {
			if item == nil || item.MessageID != id || item.MessageServerID <= 0 || item.MessageServerID == math.MaxInt ||
				(knownServerID > 0 && item.MessageServerID != knownServerID) || item.Timestamp.Unix() <= 0 || !matchingContent(item.Message, request) {
				continue
			}
			return frame{
				Event: "result", State: "published", Reference: reference(id, item.MessageServerID),
				PostID: strconv.Itoa(item.MessageServerID), PublishedAt: item.Timestamp.UTC().Format(time.RFC3339),
			}
		}
	}
	return unavailable("lookup", "lookup_unconfirmed")
}

func matchingContent(message *waE2E.Message, request runRequest) bool {
	image := message.GetImageMessage()
	if len(request.Photo) > 0 {
		photoHash := sha256.Sum256(request.Photo)
		return image != nil && image.GetCaption() == request.Text && image.GetMimetype() == request.MediaType &&
			image.GetFileLength() == uint64(len(request.Photo)) && bytes.Equal(image.GetFileSHA256(), photoHash[:])
	}
	if image != nil {
		return false
	}
	if text := message.GetConversation(); text != "" {
		return message.GetExtendedTextMessage() == nil && text == request.Text
	}
	return message.GetExtendedTextMessage().GetText() == request.Text
}
