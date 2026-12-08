#!/usr/bin/env python3
"""Inventory real runtime ELF dependencies, pinned sources and license notices.

This inventory does not assert that a prebuilt vendor binary is reproducible.
Unverified license expressions remain NOASSERTION, with full installed notices.
"""
import argparse,datetime,hashlib,importlib.metadata,json,os,pathlib,platform,re,shutil,subprocess,uuid
ROOT=pathlib.Path(__file__).resolve().parents[1]
p=argparse.ArgumentParser();p.add_argument('--output',type=pathlib.Path);a=p.parse_args();arch=platform.machine();out=a.output or ROOT/'docs'/('SBOM-'+arch+'.spdx.json');notices=out.parent/'licenses'/arch;notices.mkdir(parents=True,exist_ok=True)
def run(argv):return subprocess.run(argv,text=True,capture_output=True,timeout=20)
def sid(s):return re.sub('[^A-Za-z0-9.-]','-',s)
def sha(path):return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()
packages=[];files=[];relationships=[];owners=set();document='SPDXRef-DOCUMENT'
def package(name,version,url='NOASSERTION',license='NOASSERTION',comment=None):
 item=dict(SPDXID='SPDXRef-Package-'+sid(name+'-'+version),name=name,versionInfo=version,downloadLocation=url,filesAnalyzed=False,licenseConcluded='NOASSERTION',licenseDeclared=license,copyrightText='NOASSERTION')
 if comment:item['comment']=comment
 packages.append(item);return item['SPDXID']
core=package('rmw-multipath-cpp','0.1.0','NOASSERTION','Apache-2.0','Official rmw_zenoh API sources compiled with the checked native policy, telemetry and API/QoS changes. Existing source notices retained.')
manager=package('multipath-management','0.1.0','NOASSERTION','Apache-2.0','Optional legacy measurement adapter has no explicit repository license. That file is not relicensed by this inventory.')
relationships.extend(dict(spdxElementId=document,relationshipType='DESCRIBES',relatedSpdxElement=x) for x in (core,manager))
binaries=[ROOT/'install/rmw_multipath_cpp/lib/librmw_multipath_cpp.so',ROOT/'install/rmw_multipath_cpp/lib/libzenohc.so']
mqvpn=next((p for p in (ROOT/'.deps/mqvpn-release/root/usr/bin/mqvpn',ROOT/'.deps/mqvpn-package/usr/bin/mqvpn') if p.is_file()),None)
if mqvpn:binaries.append(mqvpn)
for binary in binaries:
 if not binary.exists():continue
 fid='SPDXRef-File-'+sid(binary.name);files.append(dict(SPDXID=fid,fileName=str(binary.relative_to(ROOT)),checksums=[dict(algorithm='SHA256',checksumValue=sha(binary))],licenseConcluded='NOASSERTION',copyrightText='NOASSERTION'))
 ldd=run(['ldd',str(binary)])
 for value in re.findall(r'(?:=>\s+)?(/[^\s()]+)',ldd.stdout):
  path=pathlib.Path(value)
  if not path.exists():continue
  result=run(['dpkg-query','-S',str(path)])
  if result.returncode:result=run(['dpkg-query','-S',str(path.resolve())])
  for line in result.stdout.splitlines():
   if ': /' in line:owners.add(line.split(': /',1)[0])
for name in ('nlohmann-json3-dev','ros-humble-zenoh-cpp-vendor','python3-yaml','iproute2','nftables','python3'):
 if run(['dpkg-query','-W','-f=${Status}',name]).stdout=='install ok installed':owners.add(name)
for owner in sorted(owners):
 result=run(['dpkg-query','-W','-f=${binary:Package}\t${Version}\t${Architecture}\t${source:Package}',owner])
 if result.returncode:continue
 name,version,cpu,source=result.stdout.split('\t');identity=package(name,version,comment='Installed Ubuntu/ROS package; exact license terms are in licenses/'+arch+'/'+sid(name)+'.copyright. Architecture: '+cpu+'; source package: '+source)
 notice=pathlib.Path('/usr/share/doc')/name.split(':')[0]/'copyright'
 if notice.exists():shutil.copy2(notice,notices/(sid(name)+'.copyright'))
 for parent in (core,manager):relationships.append(dict(spdxElementId=parent,relationshipType='DEPENDS_ON',relatedSpdxElement=identity))
for name,relative,url,license in [('rmw-zenoh','.deps/rmw_zenoh','https://github.com/ros2/rmw_zenoh','Apache-2.0'),('mqvpn','.deps/mqvpn-source','https://github.com/mp0rta/mqvpn','Apache-2.0')]:
 directory=ROOT/relative
 if not (directory/'.git').exists():continue
 commit=run(['git','-C',str(directory),'rev-parse','HEAD']).stdout.strip();identity=package(name,commit,url+'/tree/'+commit,license)
 for f in ('LICENSE','NOTICE'):
  path=directory/f
  if path.is_file():shutil.copy2(path,notices/(name+'-'+f))
 relationships.append(dict(spdxElementId=core if name=='rmw-zenoh' else manager,relationshipType='DEPENDS_ON',relatedSpdxElement=identity))
 if name=='mqvpn':
  for sub in ('third_party/xquic','third_party/lwip'):
   row=run(['git','-C',str(directory),'ls-tree','HEAD',sub]).stdout.split()
   if not row:continue
   embedded=package(sub.split('/')[-1],row[2],license='Apache-2.0' if sub.endswith('xquic') else 'BSD-3-Clause',comment='Git submodule pin in official MQVPN source; release binary reproducibility was not independently verified.')
   relationships.append(dict(spdxElementId=identity,relationshipType='CONTAINS',relatedSpdxElement=embedded))
# Traverse the actual locked Cargo normal/build dependency graph, excluding
# test-only dependencies. Include original notices next to the declared SPDX
# expression; do not infer licenses from crate names or project families.
guard=ROOT/'.deps/zenoh-guard';cargo=ROOT/'.deps/rust-toolchain/cargo/bin/cargo'
if (guard/'BUILD.json').exists() and cargo.exists():
 env=dict(os.environ,RUSTUP_HOME=str(ROOT/'.deps/rust-toolchain/rustup'),CARGO_HOME=str(ROOT/'.deps/rust-toolchain/cargo'))
 metadata=json.loads(subprocess.check_output([str(cargo),'metadata','--locked','--format-version','1','--manifest-path',str(guard/'zenoh-c/Cargo.toml'),'--features','unstable,shared-memory','--filter-platform',arch+'-unknown-linux-gnu'],env=env,stderr=subprocess.DEVNULL,timeout=120))
 nodes={r['id']:r for r in metadata['resolve']['nodes']};wanted=set();pending=[metadata['resolve']['root']]
 while pending:
  current=pending.pop()
  if current in wanted:continue
  wanted.add(current)
  pending.extend(d['pkg'] for d in nodes[current]['deps'] if any(k['kind']!='dev' for k in d['dep_kinds']))
 ids={}
 for item in metadata['packages']:
  if item['id'] not in wanted:continue
  name,version=item['name'],item['version'];source=item.get('source')
  url='https://crates.io/api/v1/crates/'+name+'/'+version+'/download' if source and source.startswith('registry+') else 'https://github.com/eclipse-zenoh/zenoh'
  identity=package('cargo-'+name,version,url,(item.get('license') or 'NOASSERTION').replace('/', ' OR '),comment='Locked native SDK normal/build dependency. Source pin and patch provenance: vendor BUILD.json. Build dependencies are included; dev-only dependencies excluded.')
  ids[item['id']]=identity;directory=pathlib.Path(item['manifest_path']).parent
  candidates={p for pattern in ('LICENSE*','NOTICE*','COPYING*') for p in directory.glob(pattern) if p.is_file()}
  if item.get('license_file'):
   notice=directory/item['license_file']
   if notice.is_file():candidates.add(notice)
  for notice in candidates:
   dest=notices/('cargo-'+sid(name+'-'+version));dest.mkdir(exist_ok=True);shutil.copy2(notice,dest/notice.name)
 for source,node in nodes.items():
  if source not in ids:continue
  for dependency in node['deps']:
   if dependency['pkg'] in ids and any(k['kind']!='dev' for k in dependency['dep_kinds']):relationships.append(dict(spdxElementId=ids[source],relationshipType='DEPENDS_ON',relatedSpdxElement=ids[dependency['pkg']]))
 relationships.append(dict(spdxElementId=core,relationshipType='DEPENDS_ON',relatedSpdxElement=ids[metadata['resolve']['root']]))
 shutil.copy2(guard/'BUILD.json',notices/'zenoh-guard-BUILD.json')
 for workspace in ('zenoh','zenoh-c'):
  for pattern in ('LICENSE*','NOTICE*'):
   for notice in (guard/workspace).glob(pattern):
    if notice.is_file():shutil.copy2(notice,notices/(workspace+'-'+notice.name))
spdx=dict(spdxVersion='SPDX-2.3',dataLicense='CC0-1.0',SPDXID=document,name='rmw-multipath-runtime-'+arch,documentNamespace='https://spdx.org/spdxdocs/rmw-multipath-'+str(uuid.uuid4()),creationInfo=dict(creators=['Tool: multipath-make-sbom.py'],created=datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')),documentComment='Observed runtime ELF closure, locked native SDK normal/build Rust dependencies, explicitly used system tools and pinned upstream source components. Not a complete operating-system or opaque firmware SBOM. NOASSERTION avoids inferring license expressions from incomplete metadata.',packages=packages,files=files,relationships=relationships)
out.parent.mkdir(parents=True,exist_ok=True);out.write_text(json.dumps(spdx,indent=2)+'\n');print(out,'packages',len(packages),'ELFs',len(files))
