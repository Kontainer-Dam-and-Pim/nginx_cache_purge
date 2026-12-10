# t/symlink.t -- a level directory swapped for a symbolic link is not followed
use Test::Nginx::Socket 'no_plan';
use File::Temp qw(tempdir);
use File::Path qw(make_path);
use Digest::MD5 qw(md5_hex);

our $tmp = tempdir(CLEANUP => 1);
chmod 0755, $tmp;
make_path("$tmp/outside", { mode => 0755 });

my $port = server_port();

sub first_level {
    my ($key) = @_;
    return substr(md5_hex($key), -1);
}

sub key_in_own_level {
    my ($prefix, @taken) = @_;
    for my $n (1 .. 1000) {
        my $l1 = first_level("$prefix$n");
        return "$prefix$n" unless grep { $_ eq $l1 } @taken;
    }
    die "no key with a free first level for $prefix\n";
}

our $build_key = "/cache/build/1";
our $build_l1  = first_level($build_key);
our $exact_key = key_in_own_level("/cache/exact/", $build_l1);
our $exact_l1  = first_level($exact_key);
our $vary_key = "/cache/vary/1";

sub move_vary_outside {
    my @files = glob("$tmp/plain/*/*/*");
    die "expected one cache file of $vary_key, found @files\n"
        unless @files == 1;
    my ($l1) = $files[0] =~ m{/plain/([0-9a-f])/[0-9a-f]{2}/[0-9a-f]{32}$}
        or die "unexpected cache file $files[0]\n";
    move_outside("plain", $l1);
}

sub move_outside {
    my ($cache, $l1) = @_;
    rename("$tmp/$cache/$l1", "$tmp/outside/$l1")
        or die "rename $tmp/$cache/$l1: $!\n";
    symlink("$tmp/outside/$l1", "$tmp/$cache/$l1")
        or die "symlink $tmp/$cache/$l1: $!\n";
}

our $HttpConfig = qq{
    proxy_cache_path $tmp/indexed levels=1:2 keys_zone=sym_idx:1m
                     inactive=60m;
    proxy_cache_path $tmp/plain levels=1:2 keys_zone=sym_plain:1m
                     inactive=60m;
    cache_purge_background_queue  on;
    cache_purge_throttle_ms       10ms;
    cache_purge_index             1m;
    cache_purge_vary_aware        on;
    upstream backend {
        server 127.0.0.1:$port;
    }
};

our $Location = qq{
    location /cache {
        proxy_pass        http://backend/origin;
        proxy_cache       sym_idx;
        proxy_cache_key   "\$uri";
        proxy_cache_valid 200 1h;
        proxy_cache_purge PURGE from 127.0.0.1;
        add_header        X-Cache \$upstream_cache_status;
    }
    location /cache/vary {
        proxy_pass        http://backend/origin-vary;
        proxy_cache       sym_plain;
        proxy_cache_key   "\$uri";
        proxy_cache_valid 200 1h;
        proxy_cache_purge PURGE from 127.0.0.1;
        add_header        X-Cache \$upstream_cache_status;
    }
    location /origin {
        return 200 "ok";
    }
    location /origin-vary {
        add_header Vary Accept-Encoding;
        return 200 "ok";
    }
};

$ENV{TEST_NGINX_SERVROOT} = server_root();
no_shuffle();
no_long_string();
run_tests();

__DATA__

=== TEST 1: fill the caches
--- http_config eval: $::HttpConfig
--- config eval: $::Location
--- request eval
["GET $::build_key", "GET $::exact_key", "GET $::vary_key"]
--- more_headers eval
["", "", "Accept-Encoding: gzip"]
--- error_code eval
[200, 200, 200]
--- wait: 0.5

=== TEST 2: the index build does not walk into a symlinked level directory
--- init
main::move_outside("indexed", $::build_l1);
--- http_config eval: $::HttpConfig
--- config eval: $::Location
--- request
PURGE /cache/build/*
--- error_code_like: ^(202|412)$
--- wait: 1

=== TEST 3: an exact purge does not delete through a symlinked level directory
--- init
main::move_outside("indexed", $::exact_l1);
--- http_config eval: $::HttpConfig
--- config eval: $::Location
--- request eval
"PURGE $::exact_key"
--- error_code: 412
--- error_log
is not a directory of the cache, skipped

=== TEST 4: a vary-aware walk does not descend into a symlinked level directory
--- init
main::move_vary_outside();
--- http_config eval: $::HttpConfig
--- config eval: $::Location
--- request eval
"PURGE $::vary_key"
--- error_code: 412

=== TEST 5: the files behind the symbolic links are all still there
--- http_config eval: $::HttpConfig
--- config eval: $::Location
--- request eval
["GET $::build_key", "GET $::exact_key", "GET $::vary_key"]
--- more_headers eval
["", "", "Accept-Encoding: gzip"]
--- response_headers eval
["X-Cache: HIT", "X-Cache: HIT", "X-Cache: HIT"]
