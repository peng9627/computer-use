#import <AVFoundation/AVFoundation.h>
#import <Foundation/Foundation.h>

#include <errno.h>
#include <math.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>

static NSLock *gEmitLock = nil;

static void emitJSON(NSDictionary *payload) {
    if (!payload) {
        return;
    }
    NSError *error = nil;
    NSData *data = [NSJSONSerialization dataWithJSONObject:payload options:0 error:&error];
    if (!data) {
        return;
    }
    @synchronized (gEmitLock) {
        fwrite(data.bytes, 1, data.length, stdout);
        fputc('\n', stdout);
        fflush(stdout);
    }
}

static void emitFatal(NSString *code, NSString *message, NSString *hint) {
    NSMutableDictionary *payload = [@{
        @"event": @"fatal",
        @"code": code ?: @"AUDIO_HELPER_ERROR",
        @"message": message ?: @"macOS 音频辅助程序失败",
    } mutableCopy];
    if (hint.length > 0) {
        payload[@"hint"] = hint;
    }
    emitJSON(payload);
}

static NSString *errorText(NSError *error, NSString *fallback) {
    if (error.localizedDescription.length > 0) {
        return error.localizedDescription;
    }
    return fallback;
}

// 单生产者为音频回调，单消费者为 captureQueue。转换结束才允许复用槽位。
enum { CaptureSlots = 16, CaptureMaxFrames = 4096 };
_Static_assert(ATOMIC_INT_LOCK_FREE == 2, "音频回调需要无锁索引");

@interface CapturePool : NSObject {
@public
    AVAudioPCMBuffer *buffers[CaptureSlots];
    AudioBufferList *destinations[CaptureSlots];
    AVAudioFrameCount lengths[CaptureSlots];
    UInt32 bytesPerFrame;
    atomic_uint written;
    atomic_uint consumed;
    atomic_uint failed;
}
- (instancetype)initWithFormat:(AVAudioFormat *)format;
@end

@implementation CapturePool
- (instancetype)initWithFormat:(AVAudioFormat *)format {
    self = [super init];
    if (!self || !format) {
        return nil;
    }
    bytesPerFrame = format.streamDescription->mBytesPerFrame;
    if (!bytesPerFrame) {
        return nil;
    }
    atomic_init(&written, 0);
    atomic_init(&consumed, 0);
    atomic_init(&failed, 0);
    for (unsigned index = 0; index < CaptureSlots; index++) {
        buffers[index] = [[AVAudioPCMBuffer alloc] initWithPCMFormat:format
                                                      frameCapacity:CaptureMaxFrames];
        if (!buffers[index]) {
            return nil;
        }
        buffers[index].frameLength = CaptureMaxFrames;
        destinations[index] = buffers[index].mutableAudioBufferList;
        for (UInt32 plane = 0; plane < destinations[index]->mNumberBuffers; plane++) {
            AudioBuffer *buffer = &destinations[index]->mBuffers[plane];
            memset(buffer->mData, 0, buffer->mDataByteSize);
        }
    }
    return self;
}
@end

static bool capturePush(CapturePool * __unsafe_unretained pool,
                        const AudioBufferList *input, AVAudioFrameCount frames) {
    unsigned next = atomic_load_explicit(&pool->written, memory_order_relaxed);
    unsigned read = atomic_load_explicit(&pool->consumed, memory_order_acquire);
    if (next - read >= CaptureSlots || !input || !frames || frames > CaptureMaxFrames) {
        return false;
    }
    unsigned index = next % CaptureSlots;
    AudioBufferList *output = pool->destinations[index];
    if (input->mNumberBuffers != output->mNumberBuffers) {
        return false;
    }
    size_t bytes = (size_t)frames * pool->bytesPerFrame;
    for (UInt32 plane = 0; plane < input->mNumberBuffers; plane++) {
        const AudioBuffer *source = &input->mBuffers[plane];
        AudioBuffer *target = &output->mBuffers[plane];
        if (!source->mData || source->mDataByteSize < bytes || target->mDataByteSize < bytes) {
            return false;
        }
        memcpy(target->mData, source->mData, bytes);
    }
    pool->lengths[index] = frames;
    atomic_store_explicit(&pool->written, next + 1, memory_order_release);
    return true;
}

static AVAudioPCMBuffer *capturePeek(CapturePool *pool) {
    unsigned read = atomic_load_explicit(&pool->consumed, memory_order_relaxed);
    if (read == atomic_load_explicit(&pool->written, memory_order_acquire)) {
        return nil;
    }
    unsigned index = read % CaptureSlots;
    AVAudioPCMBuffer *buffer = pool->buffers[index];
    buffer.frameLength = pool->lengths[index];
    return buffer;
}

static void captureAdvance(CapturePool *pool) {
    unsigned read = atomic_load_explicit(&pool->consumed, memory_order_relaxed);
    // frameLength 会同步缩短底层 mDataByteSize，归还槽位前恢复可写容量。
    pool->buffers[read % CaptureSlots].frameLength = CaptureMaxFrames;
    atomic_store_explicit(&pool->consumed, read + 1, memory_order_release);
}

@interface SayPilotAudio : NSObject

@property (nonatomic, strong) AVAudioEngine *engine;
@property (nonatomic, strong) AVAudioSinkNode *sink;
@property (nonatomic, strong) AVAudioPlayerNode *player;
@property (nonatomic, strong) AVAudioFormat *captureInputFormat;
@property (nonatomic, strong) AVAudioFormat *captureOutputFormat;
@property (nonatomic, strong) AVAudioConverter *captureConverter;
@property (nonatomic, strong) AVAudioFormat *playbackFormat;
@property (nonatomic, strong) NSMutableData *pendingPCM;
@property (nonatomic, strong) dispatch_queue_t controlQueue;
@property (nonatomic, strong) dispatch_queue_t captureQueue;
@property (nonatomic, strong) dispatch_queue_t prepareQueue;
@property (nonatomic, strong) dispatch_source_t parentTimer;
@property (nonatomic, strong) dispatch_source_t captureSignal;
@property (nonatomic, copy) NSString *currentPlaybackID;
@property (nonatomic, assign) NSUInteger playbackGeneration;
@property (nonatomic, assign) BOOL playing;
@property (atomic, assign) BOOL shuttingDown;

@end

@implementation SayPilotAudio

- (instancetype)init {
    self = [super init];
    if (!self) {
        return nil;
    }
    _controlQueue = dispatch_queue_create("com.saypilot.audio.control", DISPATCH_QUEUE_SERIAL);
    _captureQueue = dispatch_queue_create("com.saypilot.audio.capture", DISPATCH_QUEUE_SERIAL);
    _prepareQueue = dispatch_queue_create("com.saypilot.audio.prepare", DISPATCH_QUEUE_CONCURRENT);
    _pendingPCM = [NSMutableData data];
    return self;
}

- (BOOL)startWithError:(NSError **)error {
    self.engine = [[AVAudioEngine alloc] init];
    AVAudioInputNode *inputNode = self.engine.inputNode;
    if (![inputNode setVoiceProcessingEnabled:YES error:error]) {
        return NO;
    }
    // 关闭自动增益：避免把环境底噪和回声一起放大，也让 VAD 阈值保持稳定。
    inputNode.voiceProcessingAGCEnabled = NO;

    AVAudioFormat *inputFormat = [inputNode outputFormatForBus:0];
    if (!inputFormat || inputFormat.sampleRate <= 0 || inputFormat.channelCount == 0) {
        if (error) {
            *error = [NSError errorWithDomain:@"SayPilotAudio" code:1001 userInfo:@{
                NSLocalizedDescriptionKey: @"麦克风输入格式不可用",
            }];
        }
        return NO;
    }
    // VoiceProcessingIO 在 macOS 上给出的输入格式是多声道（本机为 12 声道），
    // 输入链路不支持格式转换，必须按硬件格式连接，再在转换器里取第 0 声道。
    self.captureInputFormat = inputFormat;
    self.captureOutputFormat = [[AVAudioFormat alloc] initWithCommonFormat:AVAudioPCMFormatInt16
                                                                  sampleRate:16000
                                                                    channels:1
                                                                 interleaved:YES];
    self.captureConverter = [[AVAudioConverter alloc] initFromFormat:inputFormat
                                                             toFormat:self.captureOutputFormat];
    if (!self.captureOutputFormat || !self.captureConverter) {
        if (error) {
            *error = [NSError errorWithDomain:@"SayPilotAudio" code:1002 userInfo:@{
                NSLocalizedDescriptionKey: @"无法创建麦克风格式转换器",
            }];
        }
        return NO;
    }
    if (inputFormat.channelCount > 1) {
        self.captureConverter.channelMap = @[@0];
    }

    CapturePool *pool = [[CapturePool alloc] initWithFormat:inputFormat];
    if (!pool) {
        if (error) {
            *error = [NSError errorWithDomain:@"SayPilotAudio" code:1004 userInfo:@{
                NSLocalizedDescriptionKey: @"无法分配麦克风音频缓冲区",
            }];
        }
        return NO;
    }
    dispatch_source_t signal = dispatch_source_create(DISPATCH_SOURCE_TYPE_DATA_ADD, 0, 0,
                                                      self.captureQueue);
    self.captureSignal = signal;
    __weak SayPilotAudio *weakSelf = self;
    dispatch_source_set_event_handler(signal, ^{
        [weakSelf drainCapture:pool];
    });
    dispatch_resume(signal);
    self.sink = [[AVAudioSinkNode alloc] initWithReceiverBlock:^OSStatus(
        const AudioTimeStamp *timestamp, AVAudioFrameCount frameCount, const AudioBufferList *inputData
    ) {
        (void)timestamp;
        if (frameCount > 0 && !atomic_load_explicit(&pool->failed, memory_order_relaxed)) {
            if (!capturePush(pool, inputData, frameCount)) {
                atomic_store_explicit(&pool->failed, 1, memory_order_release);
            }
            dispatch_source_merge_data(signal, 1);
        }
        return noErr;
    }];
    [self.engine attachNode:self.sink];
    [self.engine connect:inputNode to:self.sink format:self.captureInputFormat];

    self.player = [[AVAudioPlayerNode alloc] init];
    [self.engine attachNode:self.player];
    self.playbackFormat = self.captureInputFormat;
    if (!self.playbackFormat) {
        if (error) {
            *error = [NSError errorWithDomain:@"SayPilotAudio" code:1003 userInfo:@{
                NSLocalizedDescriptionKey: @"无法创建播放格式",
            }];
        }
        return NO;
    }
    [self.engine connect:self.player to:self.engine.outputNode format:self.playbackFormat];
    [self.engine prepare];
    if (![self.engine startAndReturnError:error]) {
        return NO;
    }
    [[NSNotificationCenter defaultCenter] addObserver:self
                                             selector:@selector(engineChanged:)
                                                 name:AVAudioEngineConfigurationChangeNotification
                                               object:self.engine];
    return YES;
}

- (void)engineChanged:(NSNotification *)notification {
    (void)notification;
    // 通知可能来自引擎内部线程，停机必须转到控制队列。
    dispatch_async(self.controlQueue, ^{
        if (self.shuttingDown) {
            return;
        }
        emitFatal(@"AUDIO_DEVICE_CHANGED", @"音频设备配置发生变化，全双工引擎已停止",
                  @"已回退到普通录音，重新开始监听可恢复全双工");
        [self shutdown];
        exit(4);
    });
}

- (void)drainCapture:(CapturePool *)pool {
    while (!self.shuttingDown) {
        if (atomic_load_explicit(&pool->failed, memory_order_acquire)) {
            dispatch_source_cancel(self.captureSignal);
            dispatch_async(self.controlQueue, ^{
                if (!self.shuttingDown) {
                    emitFatal(@"CAPTURE_OVERRUN", @"麦克风缓冲区已满或输入格式改变",
                              @"已回退到普通录音，重新开始监听可恢复全双工");
                    [self shutdown];
                    exit(5);
                }
            });
            return;
        }
        @autoreleasepool {
            AVAudioPCMBuffer *buffer = capturePeek(pool);
            if (!buffer) {
                return;
            }
            [self convertCaptureBuffer:buffer];
            captureAdvance(pool);
        }
    }
}

- (void)convertCaptureBuffer:(AVAudioPCMBuffer *)buffer {
    if (self.shuttingDown || buffer.frameLength == 0) {
        return;
    }
    double ratio = 16000.0 / self.captureInputFormat.sampleRate;
    AVAudioFrameCount capacity = (AVAudioFrameCount)ceil(buffer.frameLength * ratio) + 256;
    AVAudioPCMBuffer *output = [[AVAudioPCMBuffer alloc] initWithPCMFormat:self.captureOutputFormat
                                                            frameCapacity:capacity];
    if (!output) {
        return;
    }
    NSError *conversionError = nil;
    __block BOOL supplied = NO;
    [self.captureConverter convertToBuffer:output
                                     error:&conversionError
                       withInputFromBlock:^AVAudioBuffer * _Nullable(
                           AVAudioPacketCount inNumberOfPackets, AVAudioConverterInputStatus *outStatus
                       ) {
        (void)inNumberOfPackets;
        if (!supplied) {
            supplied = YES;
            *outStatus = AVAudioConverterInputStatus_HaveData;
            return buffer;
        }
        *outStatus = AVAudioConverterInputStatus_NoDataNow;
        return nil;
    }];
    if (output.frameLength > 0 && output.int16ChannelData && output.int16ChannelData[0]) {
        [self appendPCM:output.int16ChannelData[0] frames:output.frameLength];
    }
}

- (void)appendPCM:(const int16_t *)samples frames:(AVAudioFrameCount)frames {
    if (!samples || frames == 0) {
        return;
    }
    [self.pendingPCM appendBytes:samples length:(NSUInteger)frames * sizeof(int16_t)];
    const NSUInteger frameBytes = 640;
    while (self.pendingPCM.length >= frameBytes) {
        NSData *chunk = [self.pendingPCM subdataWithRange:NSMakeRange(0, frameBytes)];
        [self.pendingPCM replaceBytesInRange:NSMakeRange(0, frameBytes) withBytes:NULL length:0];
        emitJSON(@{
            @"event": @"audio",
            @"pcm": [chunk base64EncodedStringWithOptions:0],
        });
    }
}

- (NSArray<AVAudioPCMBuffer *> *)convertPlaybackFile:(NSURL *)url error:(NSError **)error {
    AVAudioFile *file = [[AVAudioFile alloc] initForReading:url error:error];
    if (!file) {
        return nil;
    }
    AVAudioFormat *sourceFormat = file.processingFormat;
    AVAudioConverter *converter = [[AVAudioConverter alloc] initFromFormat:sourceFormat
                                                                  toFormat:self.playbackFormat];
    if (!converter) {
        if (error) {
            *error = [NSError errorWithDomain:@"SayPilotAudio" code:2001 userInfo:@{
                NSLocalizedDescriptionKey: @"无法创建播放格式转换器",
            }];
        }
        return nil;
    }

    NSMutableArray<AVAudioPCMBuffer *> *buffers = [NSMutableArray array];
    AVAudioPCMBuffer *inputBuffer = [[AVAudioPCMBuffer alloc] initWithPCMFormat:sourceFormat
                                                                 frameCapacity:4096];
    if (!inputBuffer) {
        if (error) {
            *error = [NSError errorWithDomain:@"SayPilotAudio" code:2002 userInfo:@{
                NSLocalizedDescriptionKey: @"无法分配播放输入缓冲区",
            }];
        }
        return nil;
    }
    __block BOOL eof = NO;
    __block NSError *readError = nil;
    __block AVAudioFramePosition totalRead = 0;
    NSUInteger iterations = 0;
    while (iterations++ < 100000) {
        AVAudioPCMBuffer *output = [[AVAudioPCMBuffer alloc] initWithPCMFormat:self.playbackFormat
                                                               frameCapacity:8192];
        if (!output) {
            if (error) {
                *error = [NSError errorWithDomain:@"SayPilotAudio" code:2003 userInfo:@{
                    NSLocalizedDescriptionKey: @"无法分配播放输出缓冲区",
                }];
            }
            return nil;
        }
        NSError *conversionError = nil;
        AVAudioConverterOutputStatus status = [converter convertToBuffer:output
                                                                  error:&conversionError
                                                    withInputFromBlock:^AVAudioBuffer * _Nullable(
                                                        AVAudioPacketCount inNumberOfPackets,
                                                        AVAudioConverterInputStatus *outStatus
                                                    ) {
            (void)inNumberOfPackets;
            if (eof) {
                *outStatus = AVAudioConverterInputStatus_EndOfStream;
                return nil;
            }
            inputBuffer.frameLength = 0;
            NSError *localError = nil;
            BOOL ok = [file readIntoBuffer:inputBuffer error:&localError];
            if (!ok || inputBuffer.frameLength == 0) {
                eof = YES;
                if (!ok && localError) {
                    readError = localError;
                }
                *outStatus = AVAudioConverterInputStatus_EndOfStream;
                return nil;
            }
            totalRead += inputBuffer.frameLength;
            *outStatus = AVAudioConverterInputStatus_HaveData;
            return inputBuffer;
        }];
        if (output.frameLength > 0) {
            [buffers addObject:output];
        }
        if (status == AVAudioConverterOutputStatus_Error) {
            if (error) {
                *error = conversionError ?: [NSError errorWithDomain:@"SayPilotAudio" code:2004 userInfo:@{
                    NSLocalizedDescriptionKey: @"播放音频转换失败",
                }];
            }
            return nil;
        }
        if (status == AVAudioConverterOutputStatus_EndOfStream) {
            break;
        }
        if (status == AVAudioConverterOutputStatus_InputRanDry && output.frameLength == 0) {
            break;
        }
    }
    if (totalRead == 0) {
        if (error) {
            *error = readError ?: [NSError errorWithDomain:@"SayPilotAudio" code:2005 userInfo:@{
                NSLocalizedDescriptionKey: @"音频文件没有可播放内容",
            }];
        }
        return nil;
    }
    return buffers;
}

- (void)enqueueLine:(NSString *)line {
    dispatch_async(self.controlQueue, ^{
        [self handleLine:line];
    });
}

- (void)handleLine:(NSString *)line {
    NSData *data = [line dataUsingEncoding:NSUTF8StringEncoding];
    if (!data) {
        return;
    }
    id parsed = [NSJSONSerialization JSONObjectWithData:data options:0 error:nil];
    if (![parsed isKindOfClass:[NSDictionary class]]) {
        return;
    }
    NSDictionary *command = (NSDictionary *)parsed;
    NSString *name = [command[@"cmd"] isKindOfClass:[NSString class]] ? command[@"cmd"] : @"";
    if ([name isEqualToString:@"speak"]) {
        NSString *identifier = [command[@"id"] isKindOfClass:[NSString class]] ? command[@"id"] : @"";
        NSString *path = [command[@"path"] isKindOfClass:[NSString class]] ? command[@"path"] : @"";
        [self beginSpeakAtPath:path identifier:identifier];
    } else if ([name isEqualToString:@"interrupt"]) {
        [self interruptPlayback];
    } else if ([name isEqualToString:@"quit"]) {
        [self shutdown];
        exit(0);
    } else if ([name isEqualToString:@"status"]) {
        emitJSON(@{
            @"event": @"status",
            @"playing": self.playing ? @YES : @NO,
            @"voice_processing": @YES,
        });
    }
}

- (void)beginSpeakAtPath:(NSString *)path identifier:(NSString *)identifier {
    if (self.shuttingDown) {
        return;
    }
    if (self.currentPlaybackID.length > 0) {
        [self interruptPlayback];
    }
    if (identifier.length == 0 || path.length == 0) {
        emitJSON(@{
            @"event": @"response",
            @"id": identifier ?: @"",
            @"ok": @NO,
            @"error": @"INVALID_REQUEST",
            @"message": @"朗读请求缺少音频路径",
        });
        return;
    }
    self.playbackGeneration += 1;
    NSUInteger generation = self.playbackGeneration;
    self.currentPlaybackID = identifier;
    self.playing = NO;
    NSString *filePath = [path copy];
    NSString *playbackID = [identifier copy];
    dispatch_async(self.prepareQueue, ^{
        NSError *conversionError = nil;
        NSArray<AVAudioPCMBuffer *> *buffers = [self convertPlaybackFile:[NSURL fileURLWithPath:filePath]
                                                                   error:&conversionError];
        dispatch_async(self.controlQueue, ^{
            if (self.shuttingDown || generation != self.playbackGeneration
                || ![self.currentPlaybackID isEqualToString:playbackID]) {
                return;
            }
            if (!buffers || buffers.count == 0) {
                self.currentPlaybackID = nil;
                self.playing = NO;
                emitJSON(@{
                    @"event": @"response",
                    @"id": playbackID,
                    @"ok": @NO,
                    @"error": @"PLAYBACK_PREPARE_FAILED",
                    @"message": errorText(conversionError, @"无法读取 TTS 音频"),
                });
                return;
            }
            [self scheduleBuffers:buffers identifier:playbackID generation:generation];
        });
    });
}

- (void)scheduleBuffers:(NSArray<AVAudioPCMBuffer *> *)buffers
             identifier:(NSString *)identifier
             generation:(NSUInteger)generation {
    if (self.shuttingDown || generation != self.playbackGeneration
        || ![self.currentPlaybackID isEqualToString:identifier]) {
        return;
    }
    if (!self.engine.isRunning) {
        NSError *restartError = nil;
        if (![self.engine startAndReturnError:&restartError]) {
            self.currentPlaybackID = nil;
            self.playing = NO;
            emitJSON(@{
                @"event": @"response",
                @"id": identifier,
                @"ok": @NO,
                @"error": @"ENGINE_START_FAILED",
                @"message": errorText(restartError, @"无法启动音频引擎"),
            });
            return;
        }
    }
    self.player.volume = 1.0f;
    NSUInteger lastIndex = buffers.count - 1;
    for (NSUInteger index = 0; index < buffers.count; index++) {
        AVAudioPCMBuffer *buffer = buffers[index];
        if (index == lastIndex) {
            __weak SayPilotAudio *weakSelf = self;
            [self.player scheduleBuffer:buffer
                 completionCallbackType:AVAudioPlayerNodeCompletionDataPlayedBack
                      completionHandler:^(AVAudioPlayerNodeCompletionCallbackType type) {
                if (type != AVAudioPlayerNodeCompletionDataPlayedBack) {
                    return;
                }
                SayPilotAudio *strongSelf = weakSelf;
                if (!strongSelf) {
                    return;
                }
                dispatch_async(strongSelf.controlQueue, ^{
                    [strongSelf finishPlayback:identifier generation:generation];
                });
            }];
        } else {
            [self.player scheduleBuffer:buffer completionHandler:nil];
        }
    }
    self.playing = YES;
    emitJSON(@{
        @"event": @"playback_started",
        @"id": identifier,
    });
    [self.player play];
}

- (void)finishPlayback:(NSString *)identifier generation:(NSUInteger)generation {
    if (self.shuttingDown || generation != self.playbackGeneration
        || ![self.currentPlaybackID isEqualToString:identifier]) {
        return;
    }
    self.currentPlaybackID = nil;
    self.playing = NO;
    emitJSON(@{
        @"event": @"response",
        @"id": identifier,
        @"ok": @YES,
        @"interrupted": @NO,
    });
}

- (void)interruptPlayback {
    self.playbackGeneration += 1;
    NSString *identifier = self.currentPlaybackID;
    self.currentPlaybackID = nil;
    self.playing = NO;
    self.player.volume = 0.0f;
    [self.player stop];
    self.player.volume = 1.0f;
    if (identifier.length > 0) {
        emitJSON(@{
            @"event": @"response",
            @"id": identifier,
            @"ok": @YES,
            @"interrupted": @YES,
        });
    }
    emitJSON(@{ @"event": @"interrupted" });
}

- (void)shutdown {
    if (self.shuttingDown) {
        return;
    }
    self.shuttingDown = YES;
    [[NSNotificationCenter defaultCenter] removeObserver:self];
    self.playbackGeneration += 1;
    self.currentPlaybackID = nil;
    self.playing = NO;
    self.player.volume = 0.0f;
    [self.player stop];
    [self.engine stop];
    if (self.captureSignal) {
        dispatch_source_cancel(self.captureSignal);
    }
}

- (void)watchParent:(pid_t)parentPID {
    if (parentPID <= 0) {
        return;
    }
    self.parentTimer = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, self.controlQueue);
    dispatch_source_set_timer(self.parentTimer,
                              dispatch_time(DISPATCH_TIME_NOW, (int64_t)(1 * NSEC_PER_SEC)),
                              (uint64_t)(1 * NSEC_PER_SEC),
                              (uint64_t)(100 * NSEC_PER_MSEC));
    __weak SayPilotAudio *weakSelf = self;
    dispatch_source_set_event_handler(self.parentTimer, ^{
        SayPilotAudio *strongSelf = weakSelf;
        if (!strongSelf) {
            return;
        }
        if (kill(parentPID, 0) != 0 && errno == ESRCH) {
            [strongSelf shutdown];
            exit(0);
        }
    });
    dispatch_resume(self.parentTimer);
}

@end

static BOOL ensureMicrophoneAccess(void) {
    AVAuthorizationStatus status = [AVCaptureDevice authorizationStatusForMediaType:AVMediaTypeAudio];
    if (status == AVAuthorizationStatusAuthorized) {
        return YES;
    }
    if (status == AVAuthorizationStatusNotDetermined) {
        dispatch_semaphore_t semaphore = dispatch_semaphore_create(0);
        __block BOOL granted = NO;
        [AVCaptureDevice requestAccessForMediaType:AVMediaTypeAudio completionHandler:^(BOOL allowed) {
            granted = allowed;
            dispatch_semaphore_signal(semaphore);
        }];
        dispatch_time_t timeout = dispatch_time(DISPATCH_TIME_NOW, (int64_t)(30 * NSEC_PER_SEC));
        dispatch_semaphore_wait(semaphore, timeout);
        status = [AVCaptureDevice authorizationStatusForMediaType:AVMediaTypeAudio];
        if (status == AVAuthorizationStatusAuthorized) {
            return YES;
        }
        return granted;
    }
    return NO;
}

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        gEmitLock = [[NSLock alloc] init];
        pid_t parentPID = 0;
        for (int index = 1; index < argc; index++) {
            if (strcmp(argv[index], "--parent-pid") == 0 && index + 1 < argc) {
                parentPID = (pid_t)atoi(argv[index + 1]);
                index++;
            }
        }
        if (!ensureMicrophoneAccess()) {
            emitFatal(@"MIC_PERMISSION_DENIED",
                      @"没有麦克风权限，无法启动全双工监听",
                      @"请在系统设置 → 隐私与安全性 → 麦克风中允许 SayPilot Audio Helper");
            return 2;
        }
        SayPilotAudio *audio = [[SayPilotAudio alloc] init];
        NSError *startError = nil;
        if (![audio startWithError:&startError]) {
            emitFatal(@"AUDIO_ENGINE_START_FAILED",
                      errorText(startError, @"无法启动 AVAudioEngine"),
                      @"确认默认麦克风与扬声器可用，且系统版本支持 VoiceProcessingIO");
            return 3;
        }
        emitJSON(@{
            @"event": @"ready",
            @"sample_rate": @16000,
            @"voice_processing": @YES,
            @"input_sample_rate": @(audio.captureInputFormat.sampleRate),
            @"input_channels": @(audio.captureInputFormat.channelCount),
            @"agc_enabled": @(audio.engine.inputNode.isVoiceProcessingAGCEnabled),
        });
        [audio watchParent:parentPID];

        char *line = NULL;
        size_t capacity = 0;
        ssize_t length = 0;
        while ((length = getline(&line, &capacity, stdin)) > 0) {
            @autoreleasepool {
                NSString *text = [[NSString alloc] initWithBytes:line
                                                          length:(NSUInteger)length
                                                        encoding:NSUTF8StringEncoding];
                if (text.length > 0) {
                    [audio enqueueLine:text];
                }
            }
        }
        free(line);
        dispatch_sync(audio.controlQueue, ^{
            [audio shutdown];
        });
        return 0;
    }
}
