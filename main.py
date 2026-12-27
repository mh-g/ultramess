from machine import UART, Pin, WDT
import time
import binascii
import network
import gc
from simple import MQTTClient
import onewire, ds18x20

# Contains the local WIFI credentials
import credentials

# Global instances for WIFI, MQTT and watchdog
wlan = network.WLAN(network.STA_IF)
mqtt_client = None
wdt = None


# === get_topic_name ==============================================================================
def get_topic_name(which):
    return 'heat/in' if which == 0 else 'heat/out'


# === get_pins ====================================================================================
def get_pins(which):
    return {"tx": Pin(0), "rx": Pin(1)} if which == 0 else {"tx": Pin(12), "rx": Pin(13)}


# === mbus_checksum ===============================================================================
def mbus_checksum(data, skip):
    checksum = 0
    for i in range(0, len(data)):
        if i >= skip:
            checksum = checksum + int(data[i])
    return bytearray([checksum & 255])


# === check_result ================================================================================
def check_result(which, ser):
    result_char = ser.read(1)
    if result_char == b'\xe5':
        return True
    else:
        if result_char is None:
            return True
        else:
            return False


# === get_data_ultramess ==========================================================================
def get_data_ultramess(which):
    # 2.5: 2400, 8N1 to send 2.2s of alternating bits, long timeout due to slow response by Ultramess
    ser = UART(0, baudrate=2400, bits=8, parity=None, stop=1, tx=get_pins(which)['tx'], rx=get_pins(which)['rx'], timeout=500)
    tx_unused = Pin(get_pins(1 - which)['tx'], Pin.IN)
    rx_unused = Pin(get_pins(1 - which)['rx'], Pin.IN)

    # 2.5: at 2400, 8N1 to send 2.2s of alternating bits
    ser.write(b'\x55' * 528)
    ser.flush()

    # 2.5: wait 11-330 bit times (here: 170 chosen)
    time.sleep(1.2 + 170.0 / 2400.0)

    # 2.3: change parity
    ser.init(parity=0)  # 0=even

    # 2.7.1: do selection, use jokers for serial, manufacturer, ID, medium
    # 17 chars, 0.08s outgoing
    selection = b'\x68\x0B\x0B\x68\x53\xFD\x52\xFF\xFF\xFF\xFF\xFF\xFF\xFF\xFF'
    ser.write(selection)
    ser.write(mbus_checksum(selection, 4))
    ser.write(b'\x16')
    ser.flush()
    # result arrives after 0.19s - 0.30s
    check_result('Selection', ser)

    # 3.1: do application reset 0x50 (to read instant values)
    # 10 chars, 0.05s outgoing
    app_reset = b'\x68\x04\x04\x68\x53\xFD\x50\x50'
    ser.write(app_reset)
    ser.write(mbus_checksum(app_reset, 4))
    ser.write(b'\x16')
    ser.flush()
    # result arrives after 0.08s
    check_result('Application reset', ser)

    # 3.2: do read data
    # 5 chars, 0.02s
    read_data = b'\x10\x7B\xFD'
    ser.write(read_data)
    ser.write(mbus_checksum(read_data, 1))
    ser.write(b'\x16')
    ser.flush()
    # result arrives after 0.07s, is 0.71s long (ca. 173 bytes)
    answer = ser.read(200)  # 173 bytes plus some reserves
    if answer is None:
        mqtt_publish(get_topic_name(which), '\0')
    else:
        # debug output (hex dump) of received data
#        print(f'user data bytes: {binascii.hexlify(bytearray(answer), " ")}')
        mqtt_publish(get_topic_name(which), answer)

    # 2.7.2: do deselection
    # 5 chars, 0.02s
    deselection = b'\x10\x40\xfd'
    ser.write(deselection)
    ser.write(mbus_checksum(deselection, 0))
    ser.write(b'\x16')
    ser.flush()
    check_result('Deselection', ser)

    # disable old pins
    ser.deinit()

    # return bytes received
    return answer


# === get_data_logarex ============================================================================
def get_data_logarex(ser, which):
    result = ser.read()
    if result is None:
        mqtt_publish(which, '\0')
    else:
        # debug output (hex dump) of received data
#        print (f"{len(result)} bytes of obis data")
        mqtt_publish(which, binascii.hexlify(result, " ").decode())

    # return bytes received
    return result


# === get_temperature =============================================================================
def get_temperature():
    sensors = ds18x20.DS18X20(onewire.OneWire(machine.Pin(28)))
    roms = sensors.scan()
    sensors.convert_temp()
    time.sleep_ms(750)
    if len(roms) == 0:
        mqtt_publish('temperature', '\0')
        return None
    else:
        for rom in roms:
            mqtt_publish(f'temperature/{binascii.hexlify(rom).decode("utf-8")}', str(sensors.read_temp(rom)))
            return rom


# === wlan_connect ================================================================================
def wlan_connect():
    if not wlan.isconnected():
        print(f'Establishing WLAN connection to: {wlanSSID}')
        wlan.active(True)
        wlan.connect(wlanSSID, wlanPW)
        for i in range(10):
            if wdt is not None:
                wdt.feed()
            if wlan.status() < 0 or wlan.status() >= 3:
                break
            time.sleep(1)
    if wlan.isconnected():
        print(f'Success, status: {wlan.status()}')
    else:
        print(f'Failure, status: {wlan.status()}')


# === mqtt_connect ================================================================================
def mqtt_connect():
    global mqtt_client
    try:
        if mqtt_client is not None:
            try:
                mqtt_client.disconnect()
            except Exception:
                pass
            mqtt_client = None
            gc.collect()

        if mqttUser != '' and mqttPW != '':
            print(f'Connect to MQTT broker {mqttBroker} as client {mqttClient} with user {mqttUser}.')
            client = MQTTClient(mqttClient, mqttBroker, user=mqttUser, password=mqttPW, keepalive=60)
        else:
            print(f'Connect to MQTT broker {mqttBroker} as client {mqttClient}.')
            client = MQTTClient(mqttClient, mqttBroker, keepalive=60)
        client.connect()
        print('Success.')
        mqtt_client = client
        return True
    except Exception as e:
        print(f'MQTT connect failed: {e}')
        mqtt_client = None
        return False


# === mqtt_publish ================================================================================
def mqtt_publish(which, data):
    global mqtt_client
    if not wlan.isconnected():
        return

    # Reconnect if there is no active connection
    if mqtt_client is None:
        if not mqtt_connect():
            return

    try:
        mqtt_client.publish(f'{mqttTopic}{which}', data)
    except OSError:
        # Upon connection loss try to reconnect and resend once
        print('MQTT connection lost, reconnecting...')
        if mqtt_connect():
            try:
                mqtt_client.publish(f'{mqttTopic}{which}', data)
            except OSError:
                mqtt_client = None


# === main ========================================================================================
print('Starting up ...\n')

# WLAN configuration
wlanSSID = credentials.getSSID()
wlanPW = credentials.getPassword()
network.country('DE')

# MQTT configuration
mqttBroker = credentials.getBroker()
mqttClient = credentials.getClient()
mqttUser = 'mqttuser'
mqttPW = ''
mqttTopic = '/utilities/'

# Establish initial connections
wlan_connect()
if wlan.isconnected():
    mqtt_connect()

# 9600, 7E1 for Logarex LK13B
# ser_logarex = UART(1, baudrate=9600, bits=7, parity=1, stop=1, tx=Pin(4), rx=Pin(5), rxbuf=6144, timeout_char=500)

# 9600, 8N1 for EFR SGM-D4-A920N
# ser_logarex = UART(1, baudrate=9600, bits=8, parity=None, stop=1, tx=Pin(4), rx=Pin(5), invert=UART.INV_RX, rxbuf=6144, timeout_char=500)
ser_logarex = UART(1, baudrate=9600, bits=8, parity=None, stop=1, tx=Pin(4), rx=Pin(5), rxbuf=6144, timeout_char=500)

# Remember start time to start watchdog after 5 minutes (300.000 ms)
start_time = time.ticks_ms()

while True:
    # Start watchdog 5 minutes (300.000 ms) after start, if not yet active
    if wdt is None and time.ticks_diff(time.ticks_ms(), start_time) >= 300000:
        print('5 minutes elapsed. Enabling Watchdog Timer (8000 ms)...')
        wdt = WDT(timeout=8000)

    if wdt is not None:
        wdt.feed()

    # Check WIFI connection and reconnect if it was lost
    if not wlan.isconnected():
        print('WLAN disconnected, attempting reconnect...')
        wlan_connect()
        if wlan.isconnected():
            mqtt_connect()

#    print('\nReading #0')
    result = get_data_ultramess(0)
    if wdt is not None:
        wdt.feed()

#    print('\nReading #1')
    result = get_data_ultramess(1)
    if wdt is not None:
        wdt.feed()

    # Electric power is on a different UART
#    print('Reading Logarex')
    result = get_data_logarex(ser_logarex, 'electricity')
    if wdt is not None:
        wdt.feed()

#    print('Reading temperature')
    result = get_temperature()
    if wdt is not None:
        wdt.feed()

    # Cleanup working memory to avoid fragmentation and memory leaks
    gc.collect()

#    print('Pausing ...')
    time.sleep(0.25)

