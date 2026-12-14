// Exercise WebKit's shared connection pool without opening an iTerm2 window.
#import <Cocoa/Cocoa.h>
#import <WebKit/WebKit.h>

static void waitFor(WKWebView *view, NSString *expression, NSString *stage) {
    NSDate *deadline = [NSDate dateWithTimeIntervalSinceNow:8];
    while (deadline.timeIntervalSinceNow > 0) {
        __block BOOL finished = NO;
        __block BOOL ready = NO;
        [view evaluateJavaScript:expression completionHandler:^(id value, NSError *error) {
            if (error) {
                NSLog(@"%@ failed (%@)", stage, error.localizedDescription);
                exit(1);
            }
            ready = [value boolValue];
            finished = YES;
        }];
        do {
            [[NSRunLoop mainRunLoop] runUntilDate:[NSDate dateWithTimeIntervalSinceNow:0.025]];
        } while (!finished && deadline.timeIntervalSinceNow > 0);
        if (ready) return;
    }
    NSLog(@"Timed out waiting for %@", stage);
    exit(1);
}

int main(void) {
    @autoreleasepool {
        [[NSApplication sharedApplication] setActivationPolicy:NSApplicationActivationPolicyProhibited];
        char url[512];
        if (scanf("%511s", url) != 1) return 1;
        NSURL *endpoint = [NSURL URLWithString:[NSString stringWithUTF8String:url]];
        WKWebsiteDataStore *store = [WKWebsiteDataStore nonPersistentDataStore];
        NSMutableArray<WKWebView *> *views = [NSMutableArray array];
        // Keep every view alive. Six long-lived HTTP/1.1 requests used to block
        // the seventh view and all subsequent clicks at the network layer.
        for (int i = 1; i <= 8; i++) {
            WKWebViewConfiguration *config = [WKWebViewConfiguration new];
            config.websiteDataStore = store;
            WKWebView *view = [[WKWebView alloc] initWithFrame:NSMakeRect(0, 0, 320, 600)
                                                 configuration:config];
            [views addObject:view];
            [view loadRequest:[NSURLRequest requestWithURL:endpoint]];
            waitFor(view, @"!!document.querySelector('.window-row')",
                    [NSString stringWithFormat:@"sidebar %d to load", i]);
        }
        // A click in the last view must reach the server, update a streaming
        // view and refresh the overflow view. Check the other direction too.
        for (int step = 1; step <= 2; step++) {
            WKWebView *sender = step == 1 ? views.lastObject : views.firstObject;
            waitFor(sender, @"(document.querySelector('.window-row').click(), true)", @"click");
            NSString *updated = [NSString stringWithFormat:
                @"document.querySelector('.window-row').textContent.includes('revision-%d')", step];
            for (WKWebView *view in views) {
                waitFor(view, updated, [NSString stringWithFormat:
                    @"revision %d in sidebar %lu", step, (unsigned long)[views indexOfObject:view] + 1]);
            }
        }
    }
    return 0;
}
