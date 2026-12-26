// macOS Speech.framework 转写辅助程序。
//
// Python 进程直接调用 SFSpeechRecognizer 时没有 Info.plist 里的
// NSSpeechRecognitionUsageDescription，macOS TCC 会直接 SIGABRT。这里用独立
// .app bundle 承载识别请求，用途声明放在 Contents/Info.plist 中。

#import <Foundation/Foundation.h>
#import <Speech/Speech.h>
#include <errno.h>
#include <signal.h>
#include <unistd.h>

static BOOL gDone = NO;
static NSString *gText = nil;
static NSString *gError = nil;
static dispatch_source_t parentWatch;

// open -W 通过系统启动独立应用，监听进程退出时需要主动结束识别。
static void watchParent(pid_t pid) {
    if (pid <= 1) { return; }
    parentWatch = dispatch_source_create(DISPATCH_SOURCE_TYPE_PROC, pid, DISPATCH_PROC_EXIT,
                                         dispatch_get_global_queue(QOS_CLASS_DEFAULT, 0));
    if (parentWatch) {
        dispatch_source_set_event_handler(parentWatch, ^{ _exit(0); });
        dispatch_resume(parentWatch);
    }
    if (kill(pid, 0) != 0 && errno == ESRCH) { _exit(0); }
}

static void emitJSON(NSDictionary *payload) {
    NSData *data = [NSJSONSerialization dataWithJSONObject:payload options:0 error:nil];
    if (data == nil) { return; }
    NSString *text = [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding];
    if (text == nil) { return; }
    fprintf(stdout, "%s\n", text.UTF8String);
    fflush(stdout);
}

static void fail(NSString *message, NSString *code, NSString *hint) {
    NSMutableDictionary *payload = [@{
        @"ok": @NO,
        @"error": code,
        @"message": message,
    } mutableCopy];
    if (hint != nil) { payload[@"hint"] = hint; }
    emitJSON(payload);
    exit(1);
}

static NSString *statusName(SFSpeechRecognizerAuthorizationStatus status) {
    switch (status) {
        case SFSpeechRecognizerAuthorizationStatusAuthorized: return @"authorized";
        case SFSpeechRecognizerAuthorizationStatusDenied: return @"denied";
        case SFSpeechRecognizerAuthorizationStatusRestricted: return @"restricted";
        case SFSpeechRecognizerAuthorizationStatusNotDetermined: return @"not_determined";
        default: return @"unknown";
    }
}

static NSString *normalizeLanguage(NSString *raw) {
    NSString *value = [[raw stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]]
        stringByReplacingOccurrencesOfString:@"_" withString:@"-"];
    if (value.length == 0) { return @""; }
    NSString *lower = value.lowercaseString;
    if ([lower isEqualToString:@"zh"] || [lower isEqualToString:@"zh-cn"] ||
        [lower isEqualToString:@"zh-hans"]) { return @"zh-CN"; }
    if ([lower isEqualToString:@"zh-tw"] || [lower isEqualToString:@"zh-hant"]) { return @"zh-TW"; }
    if ([lower isEqualToString:@"en"] || [lower isEqualToString:@"en-us"]) { return @"en-US"; }
    if ([lower isEqualToString:@"en-gb"]) { return @"en-GB"; }
    if ([lower isEqualToString:@"ja"]) { return @"ja-JP"; }
    if ([lower isEqualToString:@"ko"]) { return @"ko-KR"; }
    return value;
}

static NSArray<NSString *> *supportedLocaleIDs(void) {
    NSMutableArray<NSString *> *out = [NSMutableArray array];
    for (NSLocale *locale in [SFSpeechRecognizer supportedLocales]) {
        if (locale.localeIdentifier != nil) { [out addObject:locale.localeIdentifier]; }
    }
    return out;
}

static NSString *resolveLocale(NSString *raw, NSArray<NSString *> *supported) {
    NSString *wanted = normalizeLanguage(raw.length > 0 ? raw : [NSLocale currentLocale].localeIdentifier);
    if ([supported containsObject:wanted]) { return wanted; }
    NSString *prefix = [[wanted lowercaseString] stringByAppendingString:@"-"];
    for (NSString *item in supported) {
        if ([item.lowercaseString hasPrefix:prefix]) { return item; }
    }
    // 系统区域可能是 Speech 未收录的变体（如 zh-SG），按主语言回退到受支持的区域。
    NSString *language = [[wanted componentsSeparatedByString:@"-"] firstObject];
    if (language.length > 0 && ![language isEqualToString:wanted]) {
        NSString *languagePrefix = [[language lowercaseString] stringByAppendingString:@"-"];
        if ([language isEqualToString:@"zh"] && [supported containsObject:@"zh-CN"]) {
            return @"zh-CN";
        }
        for (NSString *item in supported) {
            if ([item.lowercaseString hasPrefix:languagePrefix]) { return item; }
        }
    }
    return wanted;
}

static NSString *authorizationHint(SFSpeechRecognizerAuthorizationStatus status) {
    if (status == SFSpeechRecognizerAuthorizationStatusDenied) {
        return @"打开 系统设置 → 隐私与安全性 → 语音识别，允许当前终端或应用；或把 SAY_PILOT_STT_PROVIDER 改回 api";
    }
    if (status == SFSpeechRecognizerAuthorizationStatusRestricted) {
        return @"当前账户或设备策略禁止语音识别；可把 SAY_PILOT_STT_PROVIDER 改回 api";
    }
    return @"请在系统弹窗中点击允许；也可到 系统设置 → 隐私与安全性 → 语音识别 手动开启";
}

// 在后台队列请求授权，主线程跑 runloop 等待回调（Speech 回调默认在主队列）。
static SFSpeechRecognizerAuthorizationStatus requestAuthorizationSync(void) {
    __block SFSpeechRecognizerAuthorizationStatus result = SFSpeechRecognizerAuthorizationStatusNotDetermined;
    __block BOOL done = NO;
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        [SFSpeechRecognizer requestAuthorization:^(SFSpeechRecognizerAuthorizationStatus status) {
            result = status;
            done = YES;
        }];
    });
    NSDate *deadline = [NSDate dateWithTimeIntervalSinceNow:45.0];
    while (!done && [deadline timeIntervalSinceNow] > 0) {
        [[NSRunLoop currentRunLoop] runMode:NSDefaultRunLoopMode beforeDate:[NSDate dateWithTimeIntervalSinceNow:0.05]];
    }
    return result;
}

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        NSArray<NSString *> *args = [[NSProcessInfo processInfo] arguments];
        if (args.count >= 4 && [args[args.count - 2] isEqualToString:@"--parent-pid"]) {
            watchParent(args.lastObject.intValue);
            args = [args subarrayWithRange:NSMakeRange(0, args.count - 2)];
        }
        NSString *mode = args.count > 1 ? args[1] : @"status";

        if ([mode isEqualToString:@"status"]) {
            NSString *language = args.count > 2 ? args[2] : @"";
            NSArray<NSString *> *supported = supportedLocaleIDs();
            NSString *locale = resolveLocale(language, supported);
            SFSpeechRecognizerAuthorizationStatus status = [SFSpeechRecognizer authorizationStatus];
            emitJSON(@{
                @"ok": @YES,
                @"authorization": statusName(status),
                @"locale": locale,
                @"language_supported": @([supported containsObject:locale]),
                @"locales": supported,
            });
            return 0;
        }

        if ([mode isEqualToString:@"authorize"]) {
            SFSpeechRecognizerAuthorizationStatus status = [SFSpeechRecognizer authorizationStatus];
            if (status == SFSpeechRecognizerAuthorizationStatusNotDetermined) {
                status = requestAuthorizationSync();
            }
            NSString *errorCode = @"";
            NSString *message = @"";
            if (status != SFSpeechRecognizerAuthorizationStatusAuthorized) {
                if (status == SFSpeechRecognizerAuthorizationStatusDenied ||
                    status == SFSpeechRecognizerAuthorizationStatusRestricted) {
                    errorCode = @"PERMISSION_DENIED";
                    message = @"macOS 语音识别权限不可用";
                } else {
                    errorCode = @"PERMISSION_PENDING";
                    message = @"等待 macOS 语音识别授权";
                }
            }
            NSMutableDictionary *payload = [@{
                @"ok": @(status == SFSpeechRecognizerAuthorizationStatusAuthorized),
                @"authorization": statusName(status),
                @"error": errorCode,
                @"message": message,
            } mutableCopy];
            if (status != SFSpeechRecognizerAuthorizationStatusAuthorized) {
                payload[@"hint"] = authorizationHint(status);
            }
            emitJSON(payload);
            return status == SFSpeechRecognizerAuthorizationStatusAuthorized ? 0 : 1;
        }

        if (![mode isEqualToString:@"transcribe"] || args.count < 3) {
            fail(@"用法：macos-speech-helper transcribe <wav> [language] [timeout]", @"BAD_ARGUMENTS", nil);
        }

        NSString *wavPath = args[2];
        NSString *language = args.count > 3 ? args[3] : @"";
        double timeoutSeconds = args.count > 4 ? [args[4] doubleValue] : 30.0;
        if (timeoutSeconds < 1.0) { timeoutSeconds = 1.0; }
        if (timeoutSeconds > 120.0) { timeoutSeconds = 120.0; }

        NSArray<NSString *> *supported = supportedLocaleIDs();
        NSString *localeID = resolveLocale(language, supported);
        if (![supported containsObject:localeID]) {
            fail([NSString stringWithFormat:@"macOS Speech 不支持语言 %@", localeID],
                 @"LANGUAGE_NOT_SUPPORTED",
                 @"检查 SAY_PILOT_STT_LANGUAGE（如 zh / en），或在系统设置中添加听写语言；也可以把 SAY_PILOT_STT_PROVIDER 设为 api");
        }

        SFSpeechRecognizerAuthorizationStatus status = [SFSpeechRecognizer authorizationStatus];
        if (status != SFSpeechRecognizerAuthorizationStatusAuthorized) {
            if (status == SFSpeechRecognizerAuthorizationStatusDenied ||
                status == SFSpeechRecognizerAuthorizationStatusRestricted) {
                fail([NSString stringWithFormat:@"macOS 语音识别权限不可用（%@）", statusName(status)],
                     @"PERMISSION_DENIED", authorizationHint(status));
            }
            status = requestAuthorizationSync();
            if (status != SFSpeechRecognizerAuthorizationStatusAuthorized) {
                NSString *errorCode = (status == SFSpeechRecognizerAuthorizationStatusDenied ||
                                       status == SFSpeechRecognizerAuthorizationStatusRestricted)
                    ? @"PERMISSION_DENIED" : @"PERMISSION_PENDING";
                fail([NSString stringWithFormat:@"macOS 语音识别未获授权（%@）", statusName(status)],
                     errorCode, authorizationHint(status));
            }
        }

        SFSpeechRecognizer *recognizer = [[SFSpeechRecognizer alloc]
            initWithLocale:[NSLocale localeWithLocaleIdentifier:localeID]];
        if (recognizer == nil) {
            fail([NSString stringWithFormat:@"无法创建 macOS Speech 识别器：%@", localeID],
                 @"RECOGNIZER_UNAVAILABLE", @"确认系统支持该语言，或改用 OpenAI 兼容 API 转写");
        }
        if (!recognizer.isAvailable) {
            fail(@"macOS 语音识别服务当前不可用", @"RECOGNIZER_UNAVAILABLE",
                 @"检查 系统设置 → 键盘 → 听写 是否启用，或稍后重试");
        }

        if (![[NSFileManager defaultManager] fileExistsAtPath:wavPath]) {
            fail([NSString stringWithFormat:@"找不到音频文件：%@", wavPath], @"AUDIO_NOT_FOUND", nil);
        }

        SFSpeechURLRecognitionRequest *request = [[SFSpeechURLRecognitionRequest alloc]
            initWithURL:[NSURL fileURLWithPath:wavPath]];
        request.shouldReportPartialResults = NO;
        request.taskHint = SFSpeechRecognitionTaskHintDictation;
        if ([request respondsToSelector:@selector(setAddsPunctuation:)]) {
            request.addsPunctuation = YES;
        }
        // 不强制本机识别：部分语言（例如 zh-CN）的本机资源并不完整，
        // 由系统在“本机可用模型”和系统 Speech 服务之间选择更可靠。

        gDone = NO;
        gText = nil;
        gError = nil;
        __block SFSpeechRecognitionTask *task = nil;
        task = [recognizer recognitionTaskWithRequest:request
            resultHandler:^(SFSpeechRecognitionResult *result, NSError *error) {
                if (error != nil) {
                    NSString *message = error.localizedDescription ?: @"unknown error";
                    if (error.code == 1110 || error.code == 1117 ||
                        [message.lowercaseString containsString:@"no speech"]) {
                        gText = @"";
                    } else {
                        gError = message;
                    }
                    gDone = YES;
                    return;
                }
                if (result != nil && result.isFinal) {
                    gText = result.bestTranscription.formattedString ?: @"";
                    gDone = YES;
                }
            }];

        NSDate *deadline = [NSDate dateWithTimeIntervalSinceNow:timeoutSeconds];
        while (!gDone && [deadline timeIntervalSinceNow] > 0) {
            [[NSRunLoop currentRunLoop] runMode:NSDefaultRunLoopMode beforeDate:[NSDate dateWithTimeIntervalSinceNow:0.05]];
        }
        if (!gDone) {
            [task cancel];
            fail(@"macOS 语音识别超时", @"TIMEOUT",
                 @"检查网络或系统听写服务；也可以配置 API 转写作为回退");
        }
        if (gError != nil) {
            fail([NSString stringWithFormat:@"macOS 语音识别失败：%@", gError],
                 @"RECOGNITION_FAILED",
                 @"检查系统听写语言与权限；也可以配置 API 转写作为回退");
        }
        emitJSON(@{@"ok": @YES, @"text": gText ?: @"", @"locale": localeID});
        return 0;
    }
}
