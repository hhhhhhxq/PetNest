// In-process synthetic events only. Never request permissions or post to macOS.
#define main helperMain
#include "../native/macos_input/Input.m"
#undef main
#include <assert.h>

int main(void) {
    @autoreleasepool {
        int pair[2];
        assert(socketpair(AF_UNIX, SOCK_STREAM, 0, pair) == 0);
        channel = pair[0];
        held.status = 'R';
        Frame frame;
        CGEventRef key = CGEventCreateKeyboardEvent(NULL, 0, true);
        assert(key);
        animate(NULL, kCGEventKeyDown, key, NULL);
        sendFrame();
        assert(read(pair[1], &frame, sizeof(frame)) == 19);
        assert(frame.activity && !frame.keys[0] && !frame.mouse);
        detailed = YES;
        animate(NULL, kCGEventKeyDown, key, NULL);
        animate(NULL, kCGEventKeyUp, key, NULL);
        animate(NULL, kCGEventLeftMouseDown, NULL, NULL);
        animate(NULL, kCGEventLeftMouseUp, NULL, NULL);
        sendFrame();
        assert(read(pair[1], &frame, sizeof(frame)) == 19);
        assert(frame.activity && frame.keys[0] == 1 && frame.mouse == 1);
        sendFrame();
        assert(read(pair[1], &frame, sizeof(frame)) == 19);
        assert(!frame.activity && !frame.keys[0] && !frame.mouse);
        CFRelease(key);
        close(pair[0]);
        close(pair[1]);
    }
    return 0;
}
