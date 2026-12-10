from io import BytesIO
from midi import MidiError, read_timeline
from sample import fixture


def main():
    data = fixture()
    obtained = list(read_timeline(BytesIO(data)))
    assert [event.microseconds for event in obtained] == [0, 500000, 1500000]
    assert [event.status for event in obtained] == [0x90, 0x90, 0x91]
    print('Channel event times in µs:', [str(event.microseconds) for event in obtained])
    try:
        list(read_timeline(BytesIO(data[:-1])))
    except MidiError as error:
        print('Short track rejected:', error)
    else:
        raise AssertionError('short track accepted')


if __name__ == '__main__':
    main()
