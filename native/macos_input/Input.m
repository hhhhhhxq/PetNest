// Independent, opt-in animation companion. No text conversion, event log or network.
#import <AppKit/AppKit.h>
#import <CoreGraphics/CoreGraphics.h>
#import <Security/Security.h>
#import <sys/socket.h>
#import <sys/un.h>
#import <unistd.h>

// Only a running PetNest installation may receive animation frames. A bundle
// identifier on its own is not an identity for ad-hoc signed applications.
static BOOL validHost(int fd) {
    uid_t uid;
    gid_t gid;
    pid_t pid;
    socklen_t size = sizeof(pid);
    if (getpeereid(fd, &uid, &gid) || uid != getuid() ||
        getsockopt(fd, SOL_LOCAL, LOCAL_PEERPID, &pid, &size)) return NO;
    NSRunningApplication *host = [NSRunningApplication runningApplicationWithProcessIdentifier:pid];
    NSString *file = host.executableURL.URLByResolvingSymlinksInPath.path;
    NSString *expected = @"/Applications/PetNest.app/Contents/MacOS/PetNest";
    if (![file isEqual:expected] && ![file isEqual:[NSHomeDirectory() stringByAppendingString:expected]])
        return NO;
    SecCodeRef code = NULL;
    SecRequirementRef requirement = NULL;
    NSDictionary *attributes = @{(__bridge NSString *)kSecGuestAttributePid: @(pid)};
    BOOL valid = SecCodeCopyGuestWithAttributes(NULL, (__bridge CFDictionaryRef)attributes,
                     kSecCSDefaultFlags, &code) == errSecSuccess &&
        SecRequirementCreateWithString(CFSTR("identifier \"com.petnest.app\""),
                     kSecCSDefaultFlags, &requirement) == errSecSuccess &&
        SecCodeCheckValidity(code, kSecCSDefaultFlags, requirement) == errSecSuccess;
    if (code) CFRelease(code);
    if (requirement) CFRelease(requirement);
    return valid;
}

// One fixed-size snapshot, not a sequence of typed characters. In activity-only
// mode the entire key and mouse mask stays zero. Short taps last one frame.
typedef struct {
    uint8_t status, activity, keys[16], mouse;
} Frame;

static int channel;
static CFMachPortRef tap;
static CFRunLoopSourceRef source;
static Frame held, pulse;
static BOOL detailed, pending;
static double lastCheck;

static void sendFrame(void);

static void scheduleFrame(void) {
    if (pending) return;
    pending = YES;
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, NSEC_PER_SEC / 60), dispatch_get_main_queue(), ^{
        pending = NO;
        sendFrame();
    });
}

static void sendFrame(void) {
    Frame frame = held;
    frame.activity = pulse.activity;
    for (int i = 0; i < 16; i++) frame.keys[i] |= pulse.keys[i];
    frame.mouse |= pulse.mouse;
    pulse = (Frame){0};
    if (send(channel, &frame, sizeof(frame), MSG_DONTWAIT) != sizeof(frame)) exit(0);
    if (memcmp(&frame, &held, sizeof(frame))) scheduleFrame();
}

static CGEventRef animate(CGEventTapProxy proxy, CGEventType type, CGEventRef event, void *context) {
    if (type == kCGEventTapDisabledByTimeout || type == kCGEventTapDisabledByUserInput) {
        held = (Frame){.status = 'R'};
        pulse = (Frame){0};
        if (tap) CGEventTapEnable(tap, true);
    } else if (type == kCGEventKeyDown || type == kCGEventKeyUp || type == kCGEventFlagsChanged) {
        int64_t code = CGEventGetIntegerValueField(event, kCGKeyboardEventKeycode);
        BOOL down = type == kCGEventFlagsChanged ?
            CGEventSourceKeyState(kCGEventSourceStateCombinedSessionState, (CGKeyCode)code) :
            type == kCGEventKeyDown;
        if (down) pulse.activity = 1;
        if (detailed && code >= 0 && code < 128) {
            uint8_t bit = 1u << (code % 8);
            if (down) {
                held.keys[code / 8] |= bit;
                pulse.keys[code / 8] |= bit;
            } else held.keys[code / 8] &= ~bit;
        }
    } else if (detailed) {
        uint8_t bit = (type == kCGEventLeftMouseDown || type == kCGEventLeftMouseUp) ? 1 : 2;
        if (type == kCGEventLeftMouseDown || type == kCGEventRightMouseDown) {
            held.mouse |= bit;
            pulse.mouse |= bit;
        } else held.mouse &= ~bit;
    }
    scheduleFrame();
    return event;
}

static void stopTap(void) {
    if (source) {
        CFRunLoopRemoveSource(CFRunLoopGetMain(), source, kCFRunLoopCommonModes);
        CFRelease(source);
        source = NULL;
    }
    if (tap) {
        CFMachPortInvalidate(tap);
        CFRelease(tap);
        tap = NULL;
    }
    held = pulse = (Frame){0};
}

static void refresh(void) {
    if (!CGPreflightListenEventAccess()) {
        stopTap();
        held.status = 'P';
    } else if (!tap || !CGEventTapIsEnabled(tap)) {
        stopTap();
        CGEventMask mask = CGEventMaskBit(kCGEventKeyDown) | CGEventMaskBit(kCGEventKeyUp) |
            CGEventMaskBit(kCGEventFlagsChanged);
        if (detailed) mask |= CGEventMaskBit(kCGEventLeftMouseDown) | CGEventMaskBit(kCGEventLeftMouseUp)
            | CGEventMaskBit(kCGEventRightMouseDown) | CGEventMaskBit(kCGEventRightMouseUp);
        tap = CGEventTapCreate(kCGSessionEventTap, kCGHeadInsertEventTap,
                               kCGEventTapOptionListenOnly, mask, animate, NULL);
        if (tap) source = CFMachPortCreateRunLoopSource(NULL, tap, 0);
        if (source) {
            CFRunLoopAddSource(CFRunLoopGetMain(), source, kCFRunLoopCommonModes);
            CGEventTapEnable(tap, true);
        }
        if (!source || !CGEventTapIsEnabled(tap)) {
            stopTap();
            held.status = 'E';
        } else held.status = 'R';
    }
    sendFrame();
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        if (argc != 2 || argv[1][0] != '/') return 1;
        [NSApplication sharedApplication];
        struct sockaddr_un addr = {.sun_family = AF_UNIX};
        if (strlcpy(addr.sun_path, argv[1], sizeof(addr.sun_path)) >= sizeof(addr.sun_path)) return 1;
        channel = socket(AF_UNIX, SOCK_STREAM, 0);
        int yes = 1;
        if (channel < 0 || setsockopt(channel, SOL_SOCKET, SO_NOSIGPIPE, &yes, sizeof(yes)) ||
            connect(channel, (struct sockaddr *)&addr, sizeof(addr)) || !validHost(channel)) return 1;

        // Listen only while the verified app requests animation. EOF, crash
        // or a missing heartbeat terminates the helper, including its tap.
        lastCheck = NSProcessInfo.processInfo.systemUptime;
        dispatch_source_t input = dispatch_source_create(DISPATCH_SOURCE_TYPE_READ, channel, 0,
                                                         dispatch_get_main_queue());
        dispatch_source_set_event_handler(input, ^{
            char command;
            if (recv(channel, &command, 1, 0) != 1) exit(0);
            lastCheck = NSProcessInfo.processInfo.systemUptime;
            if (command == 'P') {
                if (!CGPreflightListenEventAccess()) CGRequestListenEventAccess();
            } else if (command == 'K' || command == 'A') {
                if (detailed != (command == 'K')) stopTap();
                detailed = command == 'K';
            } else exit(1);
            refresh();
        });
        dispatch_resume(input);
        [NSTimer scheduledTimerWithTimeInterval:1 repeats:YES block:^(NSTimer *timer) {
            if (NSProcessInfo.processInfo.systemUptime - lastCheck > 10) exit(0);
            if (!tap || !detailed) return;
            // Recover missed releases, for example when switching sessions.
            for (int code = 0; code < 128; code++) {
                uint8_t bit = 1u << (code % 8);
                if ((held.keys[code/8] & bit) && !CGEventSourceKeyState(kCGEventSourceStateCombinedSessionState, code))
                    held.keys[code/8] &= ~bit;
            }
            for (int button = 0; button < 2; button++)
                if ((held.mouse & (1 << button)) && !CGEventSourceButtonState(kCGEventSourceStateCombinedSessionState, button))
                    held.mouse &= ~(1 << button);
        }];
        [NSApp run];
        stopTap();
        return 0;
    }
}
