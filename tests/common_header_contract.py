#!/usr/bin/env python3
"""Copy four obsolete test expectations to the installed Humble API contract.

The unmodified official suite is always kept and reported separately. This does
not change the implementation or omit tests. The contract itself is recorded.
"""
import difflib,hashlib,json,pathlib,shutil,sys
root=pathlib.Path(__file__).resolve().parents[1];source=root/'.deps/rmw_implementation/test_rmw_implementation';out=root/'evidence/rmw-common-header-contract';target=out/'source';out.mkdir(exist_ok=True)
header=pathlib.Path('/opt/ros/humble/include/rmw/rmw/rmw.h');content=header.read_text()
for phrase in ('`RMW_RET_INVALID_ARGUMENT` if `wait_set` is NULL','`RMW_RET_INVALID_ARGUMENT` if `client` is `NULL`'):
    assert phrase in content,'installed API contract differs; review rather than change expectations blindly'
shutil.copytree(source,target,dirs_exist_ok=True)
patch=[]
for file,function,count in [('test_client.cpp','service_server_is_available_bad_args',3),('test_wait_set.cpp','rmw_destroy_wait_set',1)]:
    path=target/'test'/file;before=path.read_text();start=before.index(', '+function+')')
    end=before.find('\nTEST_F(',start+len(function));end=len(before) if end<0 else end
    block=before[start:end]
    old='EXPECT_EQ(ret, RMW_RET_ERROR)'
    assert block.count(old)==count,(file,block.count(old))
    after=before[:start]+block.replace(old,'EXPECT_EQ(ret, RMW_RET_INVALID_ARGUMENT)')+before[end:]
    path.write_text(after);patch.extend(difflib.unified_diff(before.splitlines(True),after.splitlines(True),fromfile=file,tofile=file))
(out/'header-contract.patch').write_text(''.join(patch))
(out/'PROVENANCE.json').write_text(json.dumps(dict(official_repository='https://github.com/ros2/rmw_implementation',commit='a0f867e8787cc522300e6971013c423ca59c0059',installed_header_sha256=hashlib.sha256(header.read_bytes()).hexdigest(),changed_expectations=4,excluded_tests=0,reason='Public Humble rmw.h requires INVALID_ARGUMENT for these NULL inputs; unmodified legacy test source expects ERROR.'),indent=2)+'\n')
print(target)
