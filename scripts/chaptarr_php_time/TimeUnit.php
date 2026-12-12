<?php
/*
 * Copyright (C) 2026 DUMB contributors
 * SPDX-License-Identifier: GPL-3.0-only
 *
 * Original interoperability implementation for m4b-tool. This file does not
 * incorporate the implementation of sandreas/php-time. See README.md.
 */

namespace Sandreas\Time;

class TimeUnit implements \JsonSerializable
{
    public const MILLISECOND = 1;
    public const SECOND = 1000;
    public const MINUTE = 60000;
    public const HOUR = 3600000;
    public const FORMAT_DEFAULT = '%H:%M:%S.%L';

    public const PLACEHOLDER_HOUR = 'H';
    public const PLACEHOLDER_HOUR_INT = 'h';
    public const PLACEHOLDER_MINUTE = 'M';
    public const PLACEHOLDER_MINUTE_INT = 'm';
    public const PLACEHOLDER_SECOND = 'S';
    public const PLACEHOLDER_SECOND_INT = 's';
    public const PLACEHOLDER_MILLISECOND = 'L';
    public const PLACEHOLDER_MILLISECOND_INT = 'l';
    public const REGEX_DELIMITER = '#';
    public const ESCAPE_CHARACTER = '%';

    private int|float $amount;

    public function __construct($value = 0, $unit = self::MILLISECOND)
    {
        // PHP numeric arithmetic preserves integer/float distinctions, numeric
        // strings and fractional milliseconds required by chapter calculations.
        $this->amount = $value * $unit;
    }

    public function add($value, $unit = self::MILLISECOND): void
    {
        $this->amount += $value * $unit;
    }

    public function milliseconds(): int|float
    {
        return $this->amount;
    }

    private static function scale(string $directive): int
    {
        return match (strtolower($directive)) {
            'h' => self::HOUR,
            'm' => self::MINUTE,
            's' => self::SECOND,
            'l' => self::MILLISECOND,
        };
    }

    /** @return array<array{bool,string}> literal and duration directives */
    private static function tokenize(string $pattern): array
    {
        $result = [];
        $literal = '';
        $size = strlen($pattern);
        for ($position = 0; $position < $size; $position++) {
            $character = $pattern[$position];
            if ($character !== '%') {
                $literal .= $character;
                continue;
            }
            if (++$position === $size) {
                throw new \InvalidArgumentException('Unfinished duration placeholder; use %% for a percent sign.');
            }
            $directive = $pattern[$position];
            if ($directive === '%') {
                $literal .= '%';
                continue;
            }
            if (!str_contains('HhMmSsLl', $directive)) {
                throw new \InvalidArgumentException('Unsupported duration placeholder %' . $directive);
            }
            if ($literal !== '') {
                $result[] = [false, $literal];
                $literal = '';
            }
            $result[] = [true, $directive];
        }
        if ($literal !== '') {
            $result[] = [false, $literal];
        }
        return $result;
    }

    public function format($formatString = self::FORMAT_DEFAULT): string
    {
        $tokens = self::tokenize($formatString);
        $magnitude = abs($this->amount);
        if (!is_finite((float)$magnitude) || (is_float($magnitude) && $magnitude >= PHP_INT_MAX)) {
            throw new \OutOfRangeException('Duration cannot be represented as integral milliseconds.');
        }
        // Interoperability contract: truncate only while displaying, never
        // round or mutate the fractional millisecond arithmetic value.
        $remaining = (int)$magnitude;
        $components = [];
        foreach ($tokens as [$isDirective, $text]) {
            if ($isDirective) {
                $factor = self::scale($text);
                $components[strtolower($text)] = intdiv($remaining, $factor);
                $remaining %= $factor;
            }
        }
        $result = $this->amount < 0 ? '-' : '';
        foreach ($tokens as [$isDirective, $text]) {
            if (!$isDirective) {
                $result .= $text;
                continue;
            }
            $number = (string)$components[strtolower($text)];
            $width = $text === 'L' ? 3 : 2;
            $result .= strtoupper($text) === $text ? str_pad($number, $width, '0', STR_PAD_LEFT) : $number;
        }
        return $result;
    }

    public static function fromFormat($timeUnitAsString, $formatString = self::FORMAT_DEFAULT): self
    {
        $tokens = self::tokenize($formatString);
        $expression = '';
        $fields = [];
        $seen = [];
        foreach ($tokens as [$isDirective, $text]) {
            if (!$isDirective) {
                $expression .= preg_quote($text, '#');
                continue;
            }
            if (isset($seen[$text])) {
                throw new \InvalidArgumentException('A duration parsing placeholder may occur only once: %' . $text);
            }
            $seen[$text] = true;
            $name = 'part' . count($fields);
            $fields[$name] = $text;
            $expression .= '(?<' . $name . '>[0-9]+)';
        }
        // The legacy public parser extracts an unsigned duration substring;
        // callers supply timestamp fields, not signed arithmetic expressions.
        if (preg_match('#' . $expression . '#', (string)$timeUnitAsString, $captures) !== 1) {
            throw new \InvalidArgumentException('The supplied text does not match the duration format.');
        }
        $milliseconds = 0;
        foreach ($fields as $name => $directive) {
            $digits = $captures[$name];
            if ($directive === 'L') {
                $digits = str_pad($digits, 3, '0', STR_PAD_RIGHT);
            }
            $milliseconds += ($digits + 0) * self::scale($directive);
        }
        return new self($milliseconds);
    }

    public function jsonSerialize(): mixed
    {
        return $this->amount;
    }

    public function __serialize(): array
    {
        return ['milliseconds' => $this->amount];
    }

    public function __unserialize(array $data): void
    {
        // Symfony's silence cache may contain objects from an older PHAR.
        // The legacy protected-property wire name is an observed serialized
        // data interface, not an imported implementation or executable input.
        $wireName = array_key_exists('milliseconds', $data) ? 'milliseconds' : "\0*\0milliseconds";
        if (count($data) !== 1 || !array_key_exists($wireName, $data)) {
            throw new \InvalidArgumentException('Unrecognized cached duration fields.');
        }
        $cached = $data[$wireName];
        if ((!is_int($cached) && !is_float($cached)) || !is_finite((float)$cached)) {
            throw new \InvalidArgumentException('Cached duration must contain a finite numeric value.');
        }
        $this->amount = $cached;
    }

    public function __toString(): string
    {
        return (string)$this->amount;
    }
}
