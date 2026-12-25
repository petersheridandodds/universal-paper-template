#!/usr/bin/env perl

use strict;
use warnings;
use File::Basename qw(basename);

my $filenamebase = shift @ARGV;
die "usage: " . basename($0) . " filename-base\n"
    unless defined $filenamebase && !@ARGV;

## operate on all matching .tex files in the current directory
@ARGV = glob("${filenamebase}_paper.tex");
die "no files matching ${filenamebase}_paper.tex\n" unless @ARGV;

$^I = '';                          # in-place edit, no backup
local $/;                          # slurp each file whole so the block matches across lines

while (<>) {
    ## remove the lines that read the two names off the file name
    s/ ^ \Q\newcommand{\wrapperbase}{\jobname}\E [ \t]* \r?\n //mgx;
    s/ ^ \Q%% \string_ is a plain underscore character, as file names have\E [ \t]* \r?\n //mgx;
    s/ ^ \Q\StrBefore{\wrapperbase}{\string_}[\filenamebase]\E [ \t]* \r?\n //mgx;

    ## spell the two names out
    s/\\wrapperbase/${filenamebase}_paper/g;
    s/\\filenamebase/$filenamebase/g;

    print;
}
