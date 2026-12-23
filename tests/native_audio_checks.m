#define main audioHelperMain
#import "../src/say_pilot/voice/macos_audio_helper.m"
#undef main

@interface OfflinePlayer : NSObject
@property (nonatomic) NSInteger callbackType;
@property (nonatomic, copy) AVAudioPlayerNodeCompletionHandler callback;
@property (nonatomic) float volume;
@end

@implementation OfflinePlayer
- (BOOL)isRunning { return YES; }
- (void)play {}
- (void)scheduleBuffer:(AVAudioPCMBuffer *)buffer completionHandler:(AVAudioNodeCompletionHandler)handler {
    (void)buffer;
    (void)handler;
    self.callbackType = -1;
}
- (void)scheduleBuffer:(AVAudioPCMBuffer *)buffer
  completionCallbackType:(AVAudioPlayerNodeCompletionCallbackType)type
       completionHandler:(AVAudioPlayerNodeCompletionHandler)handler {
    (void)buffer;
    self.callbackType = type;
    self.callback = handler;
}
@end

static int checkCapture(void) {
    AVAudioChannelLayout *layout = [[AVAudioChannelLayout alloc]
        initWithLayoutTag:kAudioChannelLayoutTag_DiscreteInOrder | 12];
    AVAudioFormat *format = [[AVAudioFormat alloc] initStandardFormatWithSampleRate:48000
                                                                      channelLayout:layout];
    if (!format) {
        return 3;
    }
    CapturePool *pool = [[CapturePool alloc] initWithFormat:format];
    AVAudioPCMBuffer *input = [[AVAudioPCMBuffer alloc] initWithPCMFormat:format frameCapacity:480];
    if (!pool || !input || capturePeek(pool)) {
        return 3;
    }
    for (unsigned pass = 0; pass < 3; pass++) {
        for (unsigned index = 0; index < CaptureSlots; index++) {
            input.frameLength = (index + pass) % 2 ? 480 : 160;
            input.floatChannelData[0][0] = (float)index;
            input.floatChannelData[11][input.frameLength - 1] = (float)(index + 1);
            if (!capturePush(pool, input.audioBufferList, input.frameLength)) {
                return 4;
            }
        }
        if (capturePush(pool, input.audioBufferList, input.frameLength)) {
            return 5;
        }
        for (unsigned index = 0; index < CaptureSlots; index++) {
            AVAudioPCMBuffer *buffer = capturePeek(pool);
            if (buffer.frameLength != ((index + pass) % 2 ? 480 : 160) ||
                buffer.floatChannelData[0][0] != (float)index ||
                buffer.floatChannelData[11][buffer.frameLength - 1] != (float)(index + 1)) {
                return 6;
            }
            captureAdvance(pool);
        }
    }
    if (capturePeek(pool) || capturePush(pool, input.audioBufferList, CaptureMaxFrames + 1)) {
        return 7;
    }
    return 0;
}

int main(void) {
    @autoreleasepool {
        SayPilotAudio *audio = [SayPilotAudio new];
        OfflinePlayer *player = [OfflinePlayer new];
        audio.engine = (id)player;
        audio.player = (id)player;
        audio.currentPlaybackID = @"reply";
        [audio scheduleBuffers:(id)@[[NSNull null]] identifier:@"reply" generation:0];
        if (player.callbackType != AVAudioPlayerNodeCompletionDataPlayedBack || !player.callback) {
            fprintf(stderr, "最后一块音频没有等待设备播完\n");
            return 1;
        }
        audio.playbackGeneration++;
        audio.currentPlaybackID = @"next";
        player.callback(AVAudioPlayerNodeCompletionDataPlayedBack);
        dispatch_sync(audio.controlQueue, ^{});
        if (!audio.playing || ![audio.currentPlaybackID isEqualToString:@"next"]) {
            return 2;
        }
        return checkCapture();
    }
}
