<?php
/* Copyright (C) 2026 DUMB contributors; SPDX-License-Identifier: GPL-3.0-only */

require_once __DIR__ . '/TimeUnit.php';
require_once __DIR__ . '/DateTime.php';

use Sandreas\Time\TimeUnit as Duration;
use Sandreas\DateTime\DateTime as SerializableDate;

$checks = 0;
function same(string $label, $actual, $expected): void
{
    global $checks;
    $checks++;
    if ($actual !== $expected) {
        throw new RuntimeException($label . ': expected ' . var_export($expected, true) . ', got ' . var_export($actual, true));
    }
}

function near(string $label, $actual, $expected): void
{
    global $checks;
    $checks++;
    if (abs($actual - $expected) > 0.000001) {
        throw new RuntimeException($label . ': numeric duration differs');
    }
}

function refuses(string $label, callable $action, string $kind = InvalidArgumentException::class): void
{
    global $checks;
    $checks++;
    try {
        $action();
    } catch (Throwable $error) {
        if ($error instanceof $kind) {
            return;
        }
        throw new RuntimeException($label . ': unexpected exception ' . get_class($error), 0, $error);
    }
    throw new RuntimeException($label . ': expected rejection');
}

same('default empty duration', (new Duration())->milliseconds(), 0);
same('seconds scaling', (new Duration(7, Duration::SECOND))->milliseconds(), 7000);
same('minutes scaling', (new Duration(3, Duration::MINUTE))->milliseconds(), 180000);
same('hours scaling', (new Duration(27, Duration::HOUR))->milliseconds(), 97200000);
same('numeric strings retain PHP float arithmetic', (new Duration('2.75', Duration::SECOND))->milliseconds(), 2750.0);
same('fractional millisecond storage', (new Duration(0.5))->milliseconds(), 0.5);
near('fractional second storage', (new Duration(1.2345, Duration::SECOND))->milliseconds(), 1234.5);
same('zero numeric multiplier', (new Duration(19, 0))->milliseconds(), 0);
same('custom numeric multiplier', (new Duration(19, 2))->milliseconds(), 38);
same('negative numeric multiplier', (new Duration(19, -1))->milliseconds(), -19);
refuses('invalid numeric value', fn() => new Duration('invalid'), TypeError::class);
refuses('invalid numeric unit', fn() => new Duration(1, 'second'), TypeError::class);
refuses('invalid compound unit', fn() => new Duration(1, []), TypeError::class);

$mutable = new Duration(7.25, Duration::SECOND);
same('add returns null', $mutable->add(0.5), null);
same('add retains fractions', $mutable->milliseconds(), 7250.5);
$mutable->add(-1, Duration::SECOND);
same('subtract with add', $mutable->milliseconds(), 6250.5);
$copy = clone $mutable;
$copy->add(2, Duration::MINUTE);
same('clone arithmetic', $copy->milliseconds(), 126250.5);
same('clone leaves original unchanged', $mutable->milliseconds(), 6250.5);
refuses('failed add rejects invalid multiplier', fn() => $mutable->add(1, 'bad'), TypeError::class);
same('failed add leaves original unchanged', $mutable->milliseconds(), 6250.5);

$formatCases = [
    [0, Duration::FORMAT_DEFAULT, '00:00:00.000'],
    [0.999, Duration::FORMAT_DEFAULT, '00:00:00.000'],
    [-0.999, Duration::FORMAT_DEFAULT, '-00:00:00.000'],
    [999.999, Duration::FORMAT_DEFAULT, '00:00:00.999'],
    [59999.999, Duration::FORMAT_DEFAULT, '00:00:59.999'],
    [60000, Duration::FORMAT_DEFAULT, '00:01:00.000'],
    [3600000, Duration::FORMAT_DEFAULT, '01:00:00.000'],
    [360001042.999, Duration::FORMAT_DEFAULT, '100:00:01.042'],
    [-62003.5, Duration::FORMAT_DEFAULT, '-00:01:02.003'],
    [3661007, '%M:%S.%L', '61:01.007'],
    [3661007, '%h:%m:%s.%l', '1:1:1.7'],
    [3661007, '%S.%L', '3661.007'],
    [3661007, '%S.%l', '3661.7'],
    [3661007, '%L', '3661007'],
    [3661007, '%m:%L', '61:1007'],
    [300, '%%%L%%', '%300%'],
    [300, '%%H', '%H'],
    [3661007, 'duration [%H:%M:%S.%L]', 'duration [01:01:01.007]'],
    [3661007, '%h|%H', '0|00'],
    [3661007, '%S/%s', '00/0'],
    [3661007, '%S.%L.%l', '3661.000.0'],
    [3661007, '%S-%H', '3661-00'],
];
foreach ($formatCases as [$value, $pattern, $expected]) {
    $duration = new Duration($value);
    same('display ' . $pattern . ' for ' . $value, $duration->format($pattern), $expected);
    same('display does not mutate', $duration->milliseconds(), $value);
}
refuses('unknown display directive', fn() => (new Duration())->format('%Q'));
refuses('unfinished display directive', fn() => (new Duration())->format('duration %'));
refuses('nonfinite display value', fn() => (new Duration(INF))->format(), OutOfRangeException::class);

$parseCases = [
    ['00:00:00.000', Duration::FORMAT_DEFAULT, 0],
    ['00:01:02.03', Duration::FORMAT_DEFAULT, 62030],
    ['8:09.4', '%M:%S.%L', 489400],
    ['16:42:10', '%H:%M:%S', 60130000],
    ['02:03:04', '%M:%S:%L', 123040],
    ['00.08', '%S.%L', 80],
    ['00.08', '%S.%l', 8],
    ['02.1234', '%S.%L', 3234],
    ['2', '%L', 200],
    ['20', '%L', 200],
    ['1234', '%L', 1234],
    ['90', '%m', 5400000],
    ['1', '%h', 3600000],
    ['7', '%s', 7000],
    ['7', '%l', 7],
    ['%300%', '%%%L%%', 300],
    ['prefix 00:00:03.125 suffix', Duration::FORMAT_DEFAULT, 3125],
    ['-00:00:03.125', Duration::FORMAT_DEFAULT, 3125],
    ['[61]+.01#007', '[%M]+.%S#%L', 3661007],
];
foreach ($parseCases as [$text, $pattern, $expected]) {
    same('parse ' . $pattern . ' from ' . $text, Duration::fromFormat($text, $pattern)->milliseconds(), $expected);
}
foreach ([0, 1, 9, 10, 99, 100, 999, 1000, 999999, 3600001, 359999999, 936000003] as $value) {
    same('positive millisecond roundtrip ' . $value, Duration::fromFormat((new Duration($value))->format())->milliseconds(), $value);
}
refuses('unknown parsing directive', fn() => Duration::fromFormat('1', '%x'));
refuses('unfinished parsing directive', fn() => Duration::fromFormat('1', '%'));
refuses('duplicate parsing directive', fn() => Duration::fromFormat('1 2', '%S %S'));
refuses('missing timestamp field', fn() => Duration::fromFormat('.5', '%S.%L'));
refuses('unmatched timestamp', fn() => Duration::fromFormat('none', Duration::FORMAT_DEFAULT));

$fraction = new Duration(1234.5);
same('JSON serialize scalar', $fraction->jsonSerialize(), 1234.5);
same('JSON encodes number not string', json_encode($fraction, JSON_THROW_ON_ERROR), '1234.5');
same('string preserves fractional arithmetic', (string)$fraction, '1234.5');
same('negative string serialization', (string)(new Duration(-3.125)), '-3.125');
same('native serialization roundtrip', unserialize(serialize($fraction), ['allowed_classes' => [Duration::class]])->milliseconds(), 1234.5);
$legacyCache = 'O:22:"Sandreas\\Time\\TimeUnit":1:{s:15:"' . "\0*\0milliseconds" . '";d:1234.5;}';
$restored = unserialize($legacyCache, ['allowed_classes' => [Duration::class]]);
same('legacy silence cache hydration', $restored->milliseconds(), 1234.5);
$restored->add(0.5);
same('legacy cache remains mutable', $restored->milliseconds(), 1235.0);
refuses('cache missing numeric state', fn() => $fraction->__unserialize([]));
refuses('cache rejects objects', fn() => $fraction->__unserialize(['milliseconds' => new stdClass()]));
refuses('cache rejects numeric strings', fn() => $fraction->__unserialize(['milliseconds' => '1']));
refuses('cache rejects nonfinite values', fn() => $fraction->__unserialize(['milliseconds' => INF]));
refuses('cache rejects ambiguous fields', fn() => $fraction->__unserialize(['milliseconds' => 1, 'extra' => 2]));
same('cache refusal leaves object unchanged', $fraction->milliseconds(), 1234.5);

$date = new SerializableDate('2032-06-15T14:30:45.123456+05:45');
same('date RFC3339 string', (string)$date, '2032-06-15T14:30:45+05:45');
same('date native microseconds preserved', $date->format('u'), '123456');
same('date JSON string', json_encode([$date], JSON_THROW_ON_ERROR), '["2032-06-15T14:30:45+05:45"]');
$tomorrow = clone $date;
$tomorrow->modify('+1 day');
same('date inherited arithmetic', (string)$tomorrow, '2032-06-16T14:30:45+05:45');
same('date clone independence', (string)$date, '2032-06-15T14:30:45+05:45');

echo json_encode(['contract' => 'dumb-php-time-v1', 'status' => 'passed', 'checks' => $checks, 'php' => PHP_VERSION], JSON_THROW_ON_ERROR), PHP_EOL;
