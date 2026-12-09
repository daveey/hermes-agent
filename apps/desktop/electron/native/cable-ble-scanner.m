// macOS CoreBluetooth BLE scanner for FIDO2 Hybrid (caBLE v2) passkey QR pairing.
// Scans for BLE advertisements containing FIDO Alliance 16-bit Service UUID 0xFFF9
// (and legacy Google caBLE 0xFDE2) and emits newline-delimited JSON to stdout.
// Exits cleanly on SIGTERM, SIGINT, or stdin EOF so it never orphans.

#import <CoreBluetooth/CoreBluetooth.h>
#import <Foundation/Foundation.h>
#include <dispatch/dispatch.h>
#include <signal.h>
#include <stdio.h>
#include <unistd.h>

static void emitLine(const char *json) {
  fprintf(stdout, "%s\n", json);
  fflush(stdout);
}

static NSString *stateName(CBManagerState state) {
  switch (state) {
    case CBManagerStatePoweredOn:
      return @"poweredOn";
    case CBManagerStatePoweredOff:
      return @"poweredOff";
    case CBManagerStateUnauthorized:
      return @"unauthorized";
    case CBManagerStateUnsupported:
      return @"unsupported";
    case CBManagerStateResetting:
      return @"resetting";
    case CBManagerStateUnknown:
    default:
      return @"unknown";
  }
}

@interface CableBleScanner : NSObject <CBCentralManagerDelegate>
@property(nonatomic, strong) CBCentralManager *central;
@property(nonatomic, strong) CBUUID *fidoServiceUUID;
@property(nonatomic, strong) CBUUID *legacyServiceUUID;
@property(nonatomic, assign) BOOL scanning;
- (void)start;
- (void)stop;
@end

@implementation CableBleScanner

- (instancetype)init {
  self = [super init];
  if (self) {
    _fidoServiceUUID = [CBUUID UUIDWithString:@"FFF9"];
    _legacyServiceUUID = [CBUUID UUIDWithString:@"FDE2"];
  }
  return self;
}

- (void)start {
  dispatch_queue_t queue = dispatch_queue_create("com.nousresearch.hermes.cable-ble", DISPATCH_QUEUE_SERIAL);
  // ShowPowerAlert=NO avoids blocking modal OS alerts; Electron surfaces status in the QR modal.
  NSDictionary *options = @{CBCentralManagerOptionShowPowerAlertKey : @NO};
  self.central = [[CBCentralManager alloc] initWithDelegate:self queue:queue options:options];
}

- (void)stop {
  if (self.scanning && self.central) {
    [self.central stopScan];
    self.scanning = NO;
  }
}

- (void)centralManagerDidUpdateState:(CBCentralManager *)central {
  NSString *name = stateName(central.state);
  char buf[128];
  snprintf(buf, sizeof(buf), "{\"type\":\"state\",\"state\":\"%s\"}", [name UTF8String]);
  emitLine(buf);

  if (central.state == CBManagerStatePoweredOn) {
    if (!self.scanning) {
      self.scanning = YES;
      // Pass nil for services: CTAP 2.2 §11.4.2.2 phones put the 20-byte EID in
      // AD Type 0x16 (Service Data for 0xFFF9) without also listing 0xFFF9 in
      // Service UUIDs (a 31-byte legacy BLE advert cannot fit both). Filter on
      // CBAdvertisementDataServiceDataKey in didDiscoverPeripheral:.
      [central scanForPeripheralsWithServices:nil
                                      options:@{CBCentralManagerScanOptionAllowDuplicatesKey : @YES}];
    }
  } else {
    self.scanning = NO;
  }
}

- (void)centralManager:(CBCentralManager *)central
 didDiscoverPeripheral:(CBPeripheral *)peripheral
     advertisementData:(NSDictionary<NSString *, id> *)advertisementData
                  RSSI:(NSNumber *)RSSI {
  (void)central;
  (void)peripheral;
  (void)RSSI;

  NSDictionary<CBUUID *, NSData *> *serviceData = advertisementData[CBAdvertisementDataServiceDataKey];
  if (![serviceData isKindOfClass:[NSDictionary class]]) {
    return;
  }

  NSData *payload = serviceData[self.fidoServiceUUID];
  if (!payload) {
    payload = serviceData[self.legacyServiceUUID];
  }
  if (![payload isKindOfClass:[NSData class]] || payload.length != 20) {
    return;
  }

  const uint8_t *bytes = (const uint8_t *)payload.bytes;
  char hex[41];
  for (NSUInteger i = 0; i < 20; i++) {
    snprintf(hex + (i * 2), 3, "%02x", bytes[i]);
  }
  hex[40] = '\0';

  char buf[128];
  snprintf(buf, sizeof(buf), "{\"type\":\"advert\",\"hex\":\"%s\"}", hex);
  emitLine(buf);
}

@end

int main(int argc, const char *argv[]) {
  (void)argc;
  (void)argv;
  @autoreleasepool {
    CableBleScanner *scanner = [[CableBleScanner alloc] init];
    [scanner start];

    // Exit cleanly when parent closes stdin pipe.
    dispatch_source_t stdinSource =
        dispatch_source_create(DISPATCH_SOURCE_TYPE_READ, STDIN_FILENO, 0, dispatch_get_main_queue());
    dispatch_source_set_event_handler(stdinSource, ^{
      char tmp[64];
      ssize_t n = read(STDIN_FILENO, tmp, sizeof(tmp));
      if (n <= 0) {
        [scanner stop];
        exit(0);
      }
    });
    dispatch_resume(stdinSource);

    signal(SIGTERM, SIG_IGN);
    signal(SIGINT, SIG_IGN);
    dispatch_source_t termSource =
        dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, SIGTERM, 0, dispatch_get_main_queue());
    dispatch_source_set_event_handler(termSource, ^{
      [scanner stop];
      exit(0);
    });
    dispatch_resume(termSource);

    dispatch_source_t intSource =
        dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, SIGINT, 0, dispatch_get_main_queue());
    dispatch_source_set_event_handler(intSource, ^{
      [scanner stop];
      exit(0);
    });
    dispatch_resume(intSource);

    dispatch_main();
  }
  return 0;
}
